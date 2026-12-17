import os, io, re, base64, json, hashlib, datetime, smtplib, csv
from html import escape as html_escape
from urllib.parse import quote
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
import requests
from flask import Flask, request, send_file, jsonify, send_from_directory
from qr_catalog import CATEGORIA_FIJA as QR_CATEGORIA_FIJA, GRUPOS as QR_GRUPOS, PLANTA as QR_PLANTA, PROVEEDORES as QR_PROVEEDORES

import socket as _socket


class _SMTPIPv4(smtplib.SMTP):
    """SMTP que prefiere IPv4. El contenedor no tiene salida IPv6 y
    smtp.office365.com resuelve primero a IPv6 -> [Errno 101] Network is unreachable."""

    def _get_socket(self, host, port, timeout):
        ultimo_error = None
        infos = _socket.getaddrinfo(host, port, 0, _socket.SOCK_STREAM)
        infos.sort(key=lambda i: 0 if i[0] == _socket.AF_INET else 1)
        for familia, tipo, proto, _, direccion in infos:
            sock = None
            try:
                sock = _socket.socket(familia, tipo, proto)
                if timeout is not None:
                    sock.settimeout(timeout)
                if self.source_address:
                    sock.bind(self.source_address)
                sock.connect(direccion)
                return sock
            except OSError as e:
                ultimo_error = e
                if sock is not None:
                    sock.close()
        raise ultimo_error or OSError('No se pudo resolver ' + str(host))


app = Flask(__name__)

def ahora_mx():
    """Hora local de planta (Mexico, UTC-6). El contenedor corre en UTC."""
    return datetime.datetime.utcnow() - datetime.timedelta(hours=6)

# Envio de avisos por correo (requisiciones, etc.). Credenciales SMTP se
# configuran como variables de entorno en EasyPanel, nunca en el codigo:
# SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASS, SMTP_FROM.
def _graph_oauth_token(scope='https://outlook.office365.com/.default'):
    tenant = os.environ.get('GRAPH_TENANT_ID', '')
    client_id = os.environ.get('GRAPH_CLIENT_ID', '')
    client_secret = os.environ.get('GRAPH_CLIENT_SECRET', '')
    if not tenant or not client_id or not client_secret:
        return None, 'GRAPH_TENANT_ID/GRAPH_CLIENT_ID/GRAPH_CLIENT_SECRET no configurados'
    try:
        r = requests.post(
            'https://login.microsoftonline.com/' + tenant + '/oauth2/v2.0/token',
            data={
                'grant_type': 'client_credentials',
                'client_id': client_id,
                'client_secret': client_secret,
                'scope': scope,
            }, timeout=15,
        )
        j = r.json()
        if 'access_token' not in j:
            return None, 'Error de token: ' + json.dumps(j)
        return j['access_token'], None
    except Exception as e:
        return None, str(e)

def _tabla_items_html(o):
    items = [it for it in (o.get('items') or []) if it.get('cantidad') or it.get('descripcion')]
    if not items:
        return ''
    filas = ''.join(
        '<tr>'
        '<td style="border:1px solid #ddd;padding:5px">' + str(it.get('cantidad') or '') + '</td>'
        '<td style="border:1px solid #ddd;padding:5px">' + (it.get('unidad') or '') + '</td>'
        '<td style="border:1px solid #ddd;padding:5px">' + (it.get('descripcion') or '') + '</td>'
        '<td style="border:1px solid #ddd;padding:5px">' + (it.get('aplicacion') or '') + '</td>'
        '</tr>'
        for it in items
    )
    return (
        '<table style="border-collapse:collapse;width:100%;font-size:13px;margin-top:8px">'
        '<tr style="background:#e8f5e9">'
        '<th style="border:1px solid #ddd;padding:5px;text-align:left">Cant.</th>'
        '<th style="border:1px solid #ddd;padding:5px;text-align:left">Unidad</th>'
        '<th style="border:1px solid #ddd;padding:5px;text-align:left">Descripción</th>'
        '<th style="border:1px solid #ddd;padding:5px;text-align:left">Aplicación</th>'
        '</tr>' + filas + '</table>'
    )

def _mayor_10000_html(o):
    # Solo va en los correos a Compras
    v = o.get('mayor_10000')
    if v not in ('Sí', 'No'):
        return ''
    color = '#c62828' if v == 'Sí' else '#1a5c2a'
    return ('<p style="font-size:15px;border-left:4px solid ' + color + ';padding:6px 10px;margin:12px 0">'
            '<b>¿Valor mayor a $10,000?</b> <b style="color:' + color + '">' + v.upper() + '</b></p>')

def _justificacion_html(o):
    html = ''
    if o.get('justificacion'):
        html += (
            '<table style="border:2px solid #1a5c2a;border-collapse:collapse;margin:12px 0" cellpadding="0" cellspacing="0"><tr><td style="padding:14px 16px">'
            '<div style="font-size:13px;font-weight:bold;color:#1a5c2a;text-transform:uppercase;letter-spacing:.5px;margin-bottom:6px">Justificación</div>'
            '<div style="font-size:16px;line-height:1.5;color:#222">' + o['justificacion'] + '</div>'
            '</td></tr></table>'
        )
    if o.get('alcance'):
        html += ('<p><b>Alcance:</b><br>' + html_escape(o['alcance']).replace('\n', '<br>') + '</p>')
    adjuntos = [a for a in (o.get('adjuntos') or []) if isinstance(a, dict) and a.get('ruta')]
    if adjuntos:
        html += '<p><b>Archivos:</b><br>' + '<br>'.join(
            '<a href="' + BASE_URL_PUBLICO + '/api/requisicion/adjunto/' + quote(a['ruta']) + '">'
            + html_escape(a.get('nombre') or a['ruta']) + '</a>' for a in adjuntos) + '</p>'
    return html

def _graph_enviar(remitente, destinatario, asunto, cuerpo_html, nombre_remitente, responder_a, adjunto_pdf):
    """Envia por la API de Microsoft Graph (HTTPS, puerto 443). Requiere el permiso de aplicacion
    Mail.Send con consentimiento de administrador. Los adjuntos grandes (>3 MB) se suben por partes."""
    token, err = _graph_oauth_token('https://graph.microsoft.com/.default')
    if not token:
        return False, err
    base = 'https://graph.microsoft.com/v1.0/users/' + quote(remitente, safe='@')
    h = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'}

    def fallo(r, paso):
        return False, 'Graph (' + paso + ') ' + str(r.status_code) + ': ' + r.text[:300]

    msg = {'subject': asunto, 'body': {'contentType': 'HTML', 'content': cuerpo_html},
           'toRecipients': [{'emailAddress': {'address': destinatario}}]}
    if nombre_remitente:
        msg['from'] = {'emailAddress': {'address': remitente, 'name': nombre_remitente + ' (via Sistema ADPACK)'}}
    if responder_a:
        msg['replyTo'] = [{'emailAddress': {'address': responder_a}}]
    try:
        if not adjunto_pdf or len(adjunto_pdf[1]) < 3 * 1024 * 1024:
            if adjunto_pdf:
                msg['attachments'] = [{'@odata.type': '#microsoft.graph.fileAttachment', 'name': adjunto_pdf[0],
                                       'contentType': 'application/pdf',
                                       'contentBytes': base64.b64encode(adjunto_pdf[1]).decode('ascii')}]
            r = requests.post(base + '/sendMail', headers=h, json={'message': msg, 'saveToSentItems': True}, timeout=60)
            return (True, None) if r.status_code == 202 else fallo(r, 'sendMail')
        # Adjunto grande: borrador + sesion de carga por partes + enviar
        r = requests.post(base + '/messages', headers=h, json=msg, timeout=30)
        if r.status_code != 201:
            return fallo(r, 'borrador')
        msg_id = quote(r.json()['id'], safe='')
        datos = adjunto_pdf[1]
        r = requests.post(base + '/messages/' + msg_id + '/attachments/createUploadSession', headers=h, timeout=30,
                          json={'AttachmentItem': {'attachmentType': 'file', 'name': adjunto_pdf[0],
                                                   'size': len(datos), 'contentType': 'application/pdf'}})
        if r.status_code != 201:
            return fallo(r, 'carga')
        url = r.json()['uploadUrl']
        parte = 320 * 1024 * 10  # multiplo de 320 KB, menor a 4 MB
        for i in range(0, len(datos), parte):
            trozo = datos[i:i + parte]
            r = requests.put(url, data=trozo, timeout=60, headers={
                'Content-Length': str(len(trozo)),
                'Content-Range': 'bytes %d-%d/%d' % (i, i + len(trozo) - 1, len(datos))})
            if r.status_code not in (200, 201):
                return fallo(r, 'subir adjunto')
        r = requests.post(base + '/messages/' + msg_id + '/send', headers=h, timeout=30)
        return (True, None) if r.status_code == 202 else fallo(r, 'enviar')
    except Exception as e:
        return False, 'Graph: ' + str(e)


def enviar_correo(destinatario, asunto, cuerpo_html, nombre_remitente=None, responder_a=None, adjunto_pdf=None):
    """adjunto_pdf: (nombre_archivo, bytes), opcional."""
    if not destinatario:
        return False, 'Falta destinatario'
    remitente = os.environ.get('GRAPH_SENDER_EMAIL', '')
    usa_graph = bool(remitente and os.environ.get('GRAPH_CLIENT_ID'))
    error_graph = None
    if usa_graph:
        # Primero por HTTPS (Graph); si falla, se intenta por SMTP (puerto 587)
        ok, error_graph = _graph_enviar(remitente, destinatario, asunto, cuerpo_html, nombre_remitente,
                                        responder_a, adjunto_pdf)
        if ok:
            return True, None
        print('[correo] Graph fallo, se intenta SMTP: ' + str(error_graph))
    msg = MIMEText(cuerpo_html, 'html', 'utf-8')
    if adjunto_pdf:
        cuerpo = msg
        msg = MIMEMultipart()
        msg.attach(cuerpo)
        parte = MIMEApplication(adjunto_pdf[1], _subtype='pdf')
        parte.add_header('Content-Disposition', 'attachment', filename=adjunto_pdf[0])
        msg.attach(parte)
    msg['Subject'] = asunto
    # El envio siempre se autentica con la cuenta del sistema, pero se
    # muestra con el nombre de quien genero la requisicion; si responden,
    # la respuesta llega a su correo (Reply-To), no al sistema.
    msg['From'] = ('"' + nombre_remitente + ' (via Sistema ADPACK)" <' + remitente + '>') if (nombre_remitente and remitente) else remitente
    msg['To'] = destinatario
    if responder_a:
        msg['Reply-To'] = responder_a
    if usa_graph:
        token, err = _graph_oauth_token()
        if not token:
            return False, err
        try:
            xoauth2 = base64.b64encode(
                ('user=' + remitente + '\x01auth=Bearer ' + token + '\x01\x01').encode('utf-8')
            ).decode('ascii')
            with _SMTPIPv4('smtp.office365.com', 587, timeout=15) as server:
                server.starttls()
                server.ehlo()
                code, resp = server.docmd('AUTH', 'XOAUTH2 ' + xoauth2)
                if code != 235:
                    return False, 'AUTH XOAUTH2 fallo: ' + str(code) + ' ' + str(resp)
                server.sendmail(remitente, [destinatario], msg.as_string())
            return True, None
        except Exception as e:
            return False, 'SMTP: ' + str(e) + ' | ' + str(error_graph)
    # Alternativa: SMTP clasico con usuario/contraseña (SMTP_HOST/USER/PASS/FROM)
    host = os.environ.get('SMTP_HOST', '')
    user = os.environ.get('SMTP_USER', '')
    password = os.environ.get('SMTP_PASS', '')
    if not host or not user or not password:
        return False, 'No hay SMTP ni Microsoft Graph configurados'
    port = int(os.environ.get('SMTP_PORT', '587'))
    remitente = os.environ.get('SMTP_FROM', user)
    msg.replace_header('From', ('"' + nombre_remitente + ' (via Sistema ADPACK)" <' + remitente + '>') if nombre_remitente else remitente)
    try:
        with _SMTPIPv4(host, port, timeout=15) as server:
            server.starttls()
            server.login(user, password)
            server.sendmail(remitente, [destinatario], msg.as_string())
        return True, None
    except Exception as e:
        return False, str(e)
 # ══════════════════════════════════════════════════════════
# EXTRAER DATOS DE REFACCIÓN CON IA — usando OpenAI (agregar a app.py)
# ══════════════════════════════════════════════════════════
# Requiere: pip install requests (ya viene con Flask normalmente)
# Requiere variable de entorno OPENAI_API_KEY en Easypanel
# (Project > tu servicio > Environment)
 
import requests as _requests
 
CATEGORIAS_VALIDAS_IA = [
    'Rodamientos', 'Bandas', 'Cadenas', 'Sellos', 'Filtros', 'Eléctrico', 'Hidráulico',
    'Neumático', 'Tornillería', 'Consumible', 'Control temp.', 'Contactor', 'Relevador',
    'SSR', 'Timer', 'Fuente DC', 'Resistencia', 'Electroválvula', 'Instrumento', 'Lubricante',
    'Cable', 'Terminal', 'Conector', 'Fusible', 'Pulsador', 'Selector', 'Protección',
    'Rodamiento', 'Manguera', 'Válvula', 'Herramienta', 'Otro'
]
 
 
@app.route('/api/refacciones/extraer-datos', methods=['POST'])
def extraer_datos_refaccion():
    d = request.json or {}
    foto_b64 = d.get('foto_b64', '').strip()
    media_type = d.get('media_type', 'image/jpeg')
    imagen_url = d.get('imagen_url', '').strip()

    if not foto_b64 and not imagen_url:
        return jsonify({'error': 'No se recibió imagen'}), 400

    # Si viene una URL publica, se manda tal cual a OpenAI (soporta URLs
    # remotas ademas de imagenes en base64), sin necesidad de descargarla.
    image_url_payload = imagen_url if imagen_url else f'data:{media_type};base64,{foto_b64}'

    api_key = os.environ.get('OPENAI_API_KEY')
    if not api_key:
        return jsonify({'error': 'OPENAI_API_KEY no configurada en el servidor'}), 500
 
    prompt = (
        "Eres un asistente que extrae datos de refacciones industriales a partir de fotos "
        "(etiquetas, empaques, o la pieza física).\n"
        "Responde SOLO con un JSON valido, sin texto adicional, sin backticks, con esta "
        "estructura exacta:\n"
        '{"nombre": "", "marca": "", "modelo": "", "categoria_sugerida": "", "notas": ""}\n'
        'Para "categoria_sugerida" usa EXACTAMENTE una de estas opciones si aplica, o "Otro" '
        "si no encaja: " + ", ".join(CATEGORIAS_VALIDAS_IA) + ".\n"
        'Si algun dato no es visible o no estas seguro, deja el campo como cadena vacia "".'
    )
 
    try:
        resp = _requests.post(
            'https://api.openai.com/v1/chat/completions',
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json'
            },
            json={
                'model': 'gpt-4o-mini',
                'max_tokens': 500,
                'messages': [{
                    'role': 'user',
                    'content': [
                        {'type': 'text', 'text': prompt},
                        {'type': 'image_url', 'image_url': {
                            'url': image_url_payload
                        }}
                    ]
                }],
                'response_format': {'type': 'json_object'}
            },
            timeout=30
        )
        data = resp.json()
 
        if 'error' in data:
            return jsonify({'error': data['error'].get('message', 'Error de la API de OpenAI')}), 500
 
        text = data['choices'][0]['message']['content']
        clean = text.replace('```json', '').replace('```', '').strip()
        extracted = json.loads(clean)
 
        if extracted.get('categoria_sugerida') not in CATEGORIAS_VALIDAS_IA:
            extracted['categoria_sugerida'] = 'Otro'
 
        return jsonify({'ok': True, 'data': extracted})
 
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500
 
DATA_DIR = os.environ.get('DATA_DIR', '/app/data')
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, 'reports.db')  # ya no se usa para leer/escribir; solo referencia historica

# Postgres (Supabase) no es alcanzable por TCP directo desde este contenedor
# (solo Kong, el gateway HTTP, esta en la red compartida). Todo el acceso a
# datos pasa por la API REST de Supabase (PostgREST) a traves de Kong.
SB_URL = os.environ.get('SUPABASE_INTERNAL_URL', 'http://manto_supabase_kong:8000').rstrip('/')
SB_KEY = os.environ.get('SUPABASE_SERVICE_KEY', '')

class SB:
    """Cliente minimo para la API REST de Supabase (PostgREST) via Kong."""
    def __init__(self):
        self.base = SB_URL + '/rest/v1'
        self.headers = {
            'apikey': SB_KEY,
            'Authorization': f'Bearer {SB_KEY}',
            'Content-Type': 'application/json',
        }

    def select(self, table, select='*', order=None, limit=None, **filters):
        params = {'select': select}
        params.update(filters)
        if order:
            params['order'] = order
        if limit:
            params['limit'] = limit
        r = requests.get(f'{self.base}/{table}', headers=self.headers, params=params, timeout=15)
        r.raise_for_status()
        return r.json()

    def insert(self, table, data, upsert=False, on_conflict=None, return_rows=True):
        headers = dict(self.headers)
        pref = []
        if return_rows:
            pref.append('return=representation')
        if upsert:
            pref.append('resolution=merge-duplicates')
        if pref:
            headers['Prefer'] = ','.join(pref)
        params = {'on_conflict': on_conflict} if on_conflict else {}
        r = requests.post(f'{self.base}/{table}', headers=headers, params=params, json=data, timeout=15)
        r.raise_for_status()
        return r.json() if return_rows and r.text else None

    def update(self, table, data, return_rows=True, **filters):
        headers = dict(self.headers)
        if return_rows:
            headers['Prefer'] = 'return=representation'
        r = requests.patch(f'{self.base}/{table}', headers=headers, params=filters, json=data, timeout=15)
        r.raise_for_status()
        return r.json() if return_rows and r.text else None

    def delete(self, table, return_rows=True, **filters):
        headers = dict(self.headers)
        if return_rows:
            headers['Prefer'] = 'return=representation'
        r = requests.delete(f'{self.base}/{table}', headers=headers, params=filters, timeout=15)
        r.raise_for_status()
        return r.json() if return_rows and r.text else None

sb = SB()

def init_db():
    pass  # el esquema se crea una sola vez con schema.sql en Supabase Studio

def init_users_db():
    pass  # tabla 'users' creada por schema.sql en Supabase Studio

def init_proveedores_db():
    pass  # tabla 'proveedores_extra' creada por schema.sql en Supabase Studio

init_db()
init_users_db()
init_proveedores_db()

# Seed usuario admin por defecto (upsert por email, no pisa el PIN si ya existe)
try:
    _admin_existente = sb.select('users', select='id', email='eq.marianoleyva2608@gmail.com')
    if not _admin_existente:
        sb.insert('users', {
            'nombre': 'Mariano Leyva',
            'email': 'marianoleyva2608@gmail.com',
            'pin_hash': hashlib.sha256('260881'.encode()).hexdigest(),
            'rol': 'admin',
            'permisos': 'all',
        }, return_rows=False)
    else:
        sb.update('users', {'rol': 'admin', 'permisos': 'all'}, return_rows=False,
                  email='eq.marianoleyva2608@gmail.com')
except Exception as _e:
    print(f'[seed admin] error: {_e}')

def init_estantes_db():
    pass  # tabla 'estantes' creada por schema.sql en Supabase Studio

init_estantes_db()

@app.route('/api/ajustes', methods=['GET'])
def get_ajustes():
    rows = sb.select('ajustes', select='clave,valor')
    # El catalogo de productos de Alta de material es grande: se sirve aparte (/api/altas/catalogo)
    return jsonify({r['clave']: r['valor'] for r in rows if r['clave'] != 'alta_catalogo'})

EMAIL_RE = re.compile(r'^[^@\s]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$')

def limpiar_email(valor):
    """Quita espacios y puntos/comas sobrantes al inicio o final; '' si no es un correo valido."""
    v = (valor or '').strip().strip('.,;').strip().lower()
    return v if EMAIL_RE.match(v) else ''

@app.route('/api/ajustes', methods=['POST'])
def set_ajustes():
    d = request.json or {}
    limpios = {}
    for clave, valor in d.items():
        if clave == 'alta_catalogo':
            return jsonify({'ok': False, 'error': 'El catálogo se carga desde Configuración → Catálogo de productos'}), 403
        if clave in ('hxh_metas', 'checador_movil_plantas'):
            return jsonify({'ok': False, 'error': 'Las metas de Hora por Hora se cambian desde su módulo'}), 403
        if clave == 'calc_pet_parametros':
            return jsonify({'ok': False, 'error': 'Los parámetros de PET se cambian desde Calculador'}), 403
        valor = (valor or '').strip()
        if clave.startswith('email_') and valor:
            v = limpiar_email(valor)
            if not v:
                return jsonify({'ok': False, 'error': 'Correo no válido: ' + valor}), 400
            valor = v
        elif clave == 'aprobadores_alternos' and valor:
            try:
                mapa = json.loads(valor)
            except ValueError:
                return jsonify({'ok': False, 'error': 'Formato de alternos inválido'}), 400
            nuevo = {}
            for p, a in mapa.items():
                pl, al = limpiar_email(p), limpiar_email(a)
                if not pl or not al:
                    return jsonify({'ok': False, 'error': 'Correo no válido en alternos: ' + (p if not pl else a)}), 400
                nuevo[pl] = al
            valor = json.dumps(nuevo, ensure_ascii=False)
        limpios[clave] = valor
    for clave, valor in limpios.items():
        sb.insert('ajustes', {'clave': clave, 'valor': valor}, upsert=True, on_conflict='clave', return_rows=False)
    return jsonify({'ok': True})

# Las migraciones historicas de una sola vez (restaurar cantidades desde
# excels viejos, fotos placeholder por categoria, asignar numero_parte a
# refacciones antiguas) ya no aplican: el inventario ahora se recarga
# completo con el importador de Excel de la app.
import unicodedata as _ud

def _norm(s):
    s = (s or '').strip().upper()
    s = _ud.normalize('NFKD', s).encode('ascii', 'ignore').decode('ascii')
    return s

def hash_pin(pin):
    return hashlib.sha256(pin.encode()).hexdigest()

def normalizar_link(url):
    url = (url or '').strip()
    if url and not url.lower().startswith(('http://', 'https://')):
        url = 'https://' + url
    return url

TABS_VALIDAS = ('home', 'etiquetas', 'req', 'orden', 'rsp', 'reports', 'refacciones', 'inventario', 'trazabilidad', 'banos', 'asistencia', 'cot', 'qr', 'hxh', 'checador', 'alta', 'productos', 'calc', 'settings', 'hxh_metas', 'calc_pet_param')
CARGOS_VALIDOS = ('Empleado', 'Supervisor', 'Compras', 'Dirección/Presidencia')
BASE_URL_PUBLICO = 'https://adpacksystem.cloud'

def _normalizar_permisos(permisos):
    if isinstance(permisos, list):
        permisos = ','.join(permisos)
    permisos = (permisos or '').strip()
    if permisos == 'all':
        return 'all'
    partes = [p.strip() for p in permisos.split(',') if p.strip() in TABS_VALIDAS]
    return ','.join(partes)

# Usuario dado de alta sin PIN: en pin_hash se guarda este prefijo + un token de un solo uso
PIN_PENDIENTE = 'PENDIENTE:'
PIN_TEMPORAL = '1234'  # PIN para entrar tras un reseteo; despues crea el suyo

def _nuevo_token_pin():
    import secrets as _secrets
    return _secrets.token_urlsafe(18)

def _enviar_enlace_pin(destinatario, nombre, enlace):
    cuerpo = ('<p>Hola ' + html_escape(nombre or '') + ',</p>'
              '<p>Se creó tu cuenta en el Sistema AD-PACK. Entra al siguiente enlace para crear tu PIN '
              '(es tu contraseña y tu firma electrónica; no lo compartas):</p>'
              '<p><a href="' + enlace + '">' + enlace + '</a></p>'
              '<p>El enlace solo sirve una vez.</p>')
    try:
        ok, _err = enviar_correo(destinatario, 'Crea tu PIN — Sistema AD-PACK', cuerpo)
        return bool(ok)
    except Exception:
        return False

def _es_admin(email):
    email = (email or '').strip().lower()
    if not email:
        return False
    a = sb.select('users', select='rol', email='eq.' + email)
    return bool(a) and (a[0].get('rol') or '') == 'admin'

@app.route('/api/users/crear-pin', methods=['POST'])
def crear_pin_primera_vez():
    """El usuario crea su PIN la primera vez con el enlace que le mando el admin."""
    d = request.json or {}
    token = (d.get('token') or '').strip()
    email = (d.get('email') or '').strip().lower()
    pin = (d.get('pin') or '').strip()
    if not token and not email:
        return jsonify({'error': 'Escribe tu correo'}), 400
    if len(pin) < 4:
        return jsonify({'error': 'El PIN debe tener mínimo 4 caracteres'}), 400
    if token:
        rows = sb.select('users', select='id,nombre,email,rol,permisos,supervisor_email,cargo,pin_hash', pin_hash='eq.' + PIN_PENDIENTE + token)
    else:
        rows = sb.select('users', select='id,nombre,email,rol,permisos,supervisor_email,cargo,pin_hash', email='eq.' + email)
    # Solo se puede crear si el PIN sigue pendiente (no se puede cambiar el PIN de alguien que ya lo tiene)
    rows = [r for r in rows if str(r.pop('pin_hash', '') or '').startswith(PIN_PENDIENTE)]
    if not rows:
        return jsonify({'error': 'Esta cuenta ya tiene PIN. Si lo olvidaste, pide al administrador que lo restablezca.'}), 404
    row = rows[0]
    sb.update('users', {'pin_hash': hash_pin(pin)}, return_rows=False, id='eq.' + str(row['id']))
    return jsonify({'ok': True, 'id': row['id'], 'nombre': row['nombre'], 'email': row['email'],
                    'rol': row.get('rol') or 'usuario', 'permisos': row.get('permisos') or '',
                    'supervisor_email': row.get('supervisor_email') or '', 'cargo': row.get('cargo') or 'Empleado'})

@app.route('/api/users/<int:user_id>/enlace-pin', methods=['POST'])
def enlace_pin_usuario(user_id):
    """El admin genera un enlace nuevo para que el usuario cree (o vuelva a crear) su PIN."""
    d = request.json or {}
    if not _es_admin(d.get('admin_email')):
        return jsonify({'error': 'Solo un administrador puede hacer esto'}), 403
    rows = sb.select('users', select='id,nombre,email', id='eq.' + str(user_id))
    if not rows:
        return jsonify({'error': 'Usuario no encontrado'}), 404
    token = _nuevo_token_pin()
    sb.update('users', {'pin_hash': PIN_PENDIENTE + token}, return_rows=False, id='eq.' + str(user_id))
    return jsonify({'ok': True})

@app.route('/api/users/register', methods=['POST'])
def register_user():
    d = request.json
    # Solo un administrador da de alta usuarios (salvo el primero, para arrancar el sistema)
    admin_email = (d.get('admin_email') or '').strip().lower()
    if sb.select('users', select='id', limit=1):
        a = sb.select('users', select='rol', email='eq.' + admin_email) if admin_email else []
        if not a or (a[0].get('rol') or '') != 'admin':
            return jsonify({'error': 'Solo un administrador puede registrar usuarios'}), 403
    nombre   = d.get('nombre','').strip()
    email    = d.get('email','').strip().lower()
    pin      = d.get('pin','').strip()
    rol      = d.get('rol','usuario').strip() or 'usuario'
    if rol not in ('admin', 'usuario'):
        rol = 'usuario'
    permisos = _normalizar_permisos(d.get('permisos', ''))
    supervisor_email = (d.get('supervisor_email') or '').strip()
    cargo = (d.get('cargo') or 'Empleado').strip()
    if cargo not in CARGOS_VALIDOS:
        cargo = 'Empleado'
    # El admin puede dejar el PIN vacio: el usuario lo crea la primera vez con un enlace personal
    sin_pin = not pin and bool(admin_email)
    if not nombre or not email or (not sin_pin and (not pin or len(pin) < 4)):
        return jsonify({'error': 'Nombre, email y PIN (minimo 4 caracteres) requeridos'}), 400
    token = _nuevo_token_pin() if sin_pin else ''
    try:
        sb.insert('users', {
            'nombre': nombre, 'email': email, 'pin_hash': (PIN_PENDIENTE + token) if sin_pin else hash_pin(pin),
            'rol': rol, 'permisos': permisos, 'supervisor_email': supervisor_email, 'cargo': cargo,
        }, return_rows=False)
        # Sin PIN: el usuario entra con su correo y crea su PIN la primera vez
        return jsonify({'ok': True, 'nombre': nombre, 'email': email, 'rol': rol, 'permisos': permisos, 'supervisor_email': supervisor_email, 'cargo': cargo,
                        'pin_pendiente': sin_pin})
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 409:
            return jsonify({'error': 'Este email ya esta registrado'}), 409
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/users/login', methods=['POST'])
def login_user():
    d = request.json
    email = d.get('email','').strip().lower()
    pin   = d.get('pin','').strip()
    rows = sb.select('users', select='id,nombre,email,rol,permisos,supervisor_email,cargo',
                      email='eq.' + email, pin_hash='eq.' + hash_pin(pin))
    if not rows:
        pend = sb.select('users', select='pin_hash', email='eq.' + email) if email else []
        if pend and str(pend[0].get('pin_hash') or '').startswith(PIN_PENDIENTE):
            # Primera vez o PIN reseteado: entra con el PIN temporal y crea uno nuevo
            if pin == PIN_TEMPORAL:
                return jsonify({'primer_pin': True, 'email': email}), 200
            return jsonify({'error': 'Tu PIN fue reseteado: entra con el PIN temporal ' + PIN_TEMPORAL}), 401
        return jsonify({'error': 'Email o PIN incorrecto'}), 401
    row = rows[0]
    return jsonify({'ok': True, 'id': row['id'], 'nombre': row['nombre'], 'email': row['email'],
                     'rol': row['rol'] or 'usuario', 'permisos': row['permisos'] or '',
                     'supervisor_email': row.get('supervisor_email') or '', 'cargo': row.get('cargo') or 'Empleado'})

@app.route('/api/users/verify', methods=['POST'])
def verify_user():
    d = request.json
    email = d.get('email','').strip().lower()
    pin   = d.get('pin','').strip()
    rows = sb.select('users', select='id,nombre,email,rol,permisos',
                      email='eq.' + email, pin_hash='eq.' + hash_pin(pin))
    if not rows:
        return jsonify({'ok': False, 'error': 'PIN incorrecto'}), 200
    row = rows[0]
    return jsonify({'ok': True, 'nombre': row['nombre'], 'email': row['email'],
                     'rol': row['rol'] or 'usuario', 'permisos': row['permisos'] or ''})

@app.route('/api/users', methods=['GET'])
def list_users():
    rows = sb.select('users', select='id,nombre,email,rol,permisos,supervisor_email,cargo,created_at,pin_hash', order='nombre.asc')
    for r in rows:
        # Nunca se manda el hash ni el token; solo si el PIN sigue pendiente
        r['pin_pendiente'] = str(r.pop('pin_hash', '') or '').startswith(PIN_PENDIENTE)
    return jsonify(rows)

@app.route('/api/users/<int:user_id>', methods=['PUT'])
def update_user(user_id):
    d = request.json or {}
    rows = sb.select('users', select='id,email', id='eq.' + str(user_id))
    if not rows:
        return jsonify({'error': 'Usuario no encontrado'}), 404
    row = rows[0]
    data = {}
    if 'nombre' in d and d['nombre'].strip():
        data['nombre'] = d['nombre'].strip()
    if 'rol' in d:
        rol = d['rol'] if d['rol'] in ('admin', 'usuario') else 'usuario'
        if row['email'] == 'marianoleyva2608@gmail.com' and rol != 'admin':
            return jsonify({'error': 'No se puede quitar el rol de administrador a la cuenta principal'}), 400
        data['rol'] = rol
    if 'permisos' in d:
        data['permisos'] = _normalizar_permisos(d['permisos'])
    if 'supervisor_email' in d:
        data['supervisor_email'] = (d['supervisor_email'] or '').strip()
    if 'cargo' in d:
        cargo = (d['cargo'] or 'Empleado').strip()
        data['cargo'] = cargo if cargo in CARGOS_VALIDOS else 'Empleado'
    if not data:
        return jsonify({'error': 'Nada que actualizar'}), 400
    updated = sb.update('users', data, id='eq.' + str(user_id))
    return jsonify({'ok': True, **updated[0]})

@app.route('/api/users/<int:user_id>/reset-pin', methods=['POST'])
def reset_pin_user(user_id):
    d = request.json or {}
    pin_nuevo = d.get('pin_nuevo', '').strip()
    if not pin_nuevo or len(pin_nuevo) < 4:
        return jsonify({'error': 'El PIN nuevo debe tener minimo 4 caracteres'}), 400
    rows = sb.select('users', select='id', id='eq.' + str(user_id))
    if not rows:
        return jsonify({'error': 'Usuario no encontrado'}), 404
    sb.update('users', {'pin_hash': hash_pin(pin_nuevo)}, return_rows=False, id='eq.' + str(user_id))
    return jsonify({'ok': True})

@app.route('/api/users/<int:user_id>', methods=['DELETE'])
def delete_user(user_id):
    rows = sb.select('users', select='email', id='eq.' + str(user_id))
    if not rows:
        return jsonify({'error': 'Usuario no encontrado'}), 404
    if rows[0]['email'] == 'marianoleyva2608@gmail.com':
        return jsonify({'error': 'No se puede eliminar la cuenta administradora principal'}), 400
    sb.delete('users', return_rows=False, id='eq.' + str(user_id))
    return jsonify({'ok': True})

def _parse_refacciones_excel(file):
    """Lee un archivo Excel de refacciones y devuelve (parsed, col_map, error).
    No toca la base de datos; solo interpreta el archivo. Se usa tanto para
    la vista previa como para la importacion real."""
    try:
        wb = openpyxl.load_workbook(file, data_only=True)
        ws = wb.active
    except Exception as e:
        return None, None, 'No se pudo leer el Excel: ' + str(e)

    def norm(v):
        return (str(v).strip() if v is not None else '')

    def norm_header(v):
        s = (str(v).strip().upper() if v is not None else '')
        s = _ud.normalize('NFKD', s).encode('ascii', 'ignore').decode('ascii')
        return ' '.join(s.split())

    # --- Detectar automaticamente la fila de encabezados y mapear columnas ---
    # Soporta distintos formatos/plantillas de Excel: busca en las primeras
    # 10 filas la que tenga una celda que empiece con '#' o 'REFACC'.
    HEADER_RULES = [
        ('nombre',         ['REFACC']),
        ('marca_modelo',   ['MARCA / MODELO', 'MARCA/MODELO']),
        ('marca',          ['MARCA']),
        ('modelo',         ['MODELO', 'NUM PARTE', 'NUM. PARTE']),
        ('categoria',      ['CATEGOR']),
        ('criticidad',     ['CRITICID']),
        ('seccion',        ['SECCION', 'AREA', 'EQUIPO']),
        ('cant_min',       ['CANT']),
        ('stock_actual',   ['STOCK']),
        ('tiempo_entrega', ['ENTREGA']),
        ('proveedor',      ['PROVEEDOR']),
        ('ubicacion',      ['UBICACION']),
        ('costo',          ['COSTO']),
        ('notas',          ['NOTAS', 'OBSERVAC']),
    ]

    header_row_idx = None
    col_map = {}
    all_rows = list(ws.iter_rows(values_only=True))
    for i, row in enumerate(all_rows[:10]):
        headers_norm = [norm_header(c) for c in row]
        if any(h == '#' or h.startswith('REFACC') for h in headers_norm):
            header_row_idx = i
            for col_i, h in enumerate(headers_norm):
                if not h:
                    continue
                for field, keywords in HEADER_RULES:
                    if field in col_map:
                        continue
                    if any(kw in h for kw in keywords):
                        col_map[field] = col_i
                        break
            break

    if header_row_idx is None or 'nombre' not in col_map:
        return None, None, 'No se encontro una fila de encabezados reconocible (se esperaba una columna "#" y "Refaccion/Descripcion")'

    def cell(row, field, default=None):
        idx = col_map.get(field)
        if idx is None or idx >= len(row):
            return default
        return row[idx]

    parsed = []
    seccion_actual = ''
    for row in all_rows[header_row_idx + 1:]:
        if not row or row[0] is None:
            continue
        col0 = row[0]
        if isinstance(col0, str) and ('\u258c' in col0 or col0.strip()[:1] in ('\U0001F534', '\U0001F7E1', '\U0001F7E2', '\u2139')):
            if '\u258c' in col0:
                seccion_actual = col0.replace('\u258c', '').strip()
            continue
        try:
            int(col0)
        except (ValueError, TypeError):
            continue
        nombre = norm(cell(row, 'nombre'))
        if not nombre:
            continue

        def as_int(v, default=0):
            try:
                return int(v)
            except (ValueError, TypeError):
                return default

        def as_float(v, default=0.0):
            try:
                if isinstance(v, str):
                    v = v.replace('$', '').replace(',', '').strip()
                return float(v)
            except (ValueError, TypeError):
                return default

        marca, modelo = '', ''
        if 'marca_modelo' in col_map:
            combo = norm(cell(row, 'marca_modelo'))
            if '/' in combo:
                marca, modelo = [p.strip() for p in combo.split('/', 1)]
            else:
                marca = combo
        else:
            marca = norm(cell(row, 'marca'))
            modelo = norm(cell(row, 'modelo'))

        seccion_celda = norm(cell(row, 'seccion'))
        parsed.append({
            'nombre': nombre,
            'marca': marca,
            'modelo': modelo,
            'categoria': norm(cell(row, 'categoria')),
            'criticidad': (norm(cell(row, 'criticidad')) or 'MEDIA').upper(),
            'seccion': seccion_celda or seccion_actual,
            'cant_min': as_int(cell(row, 'cant_min'), 1),
            'stock_actual': as_int(cell(row, 'stock_actual'), 0),
            'tiempo_entrega': norm(cell(row, 'tiempo_entrega')),
            'proveedor': norm(cell(row, 'proveedor')),
            'ubicacion': norm(cell(row, 'ubicacion')),
            'costo': as_float(cell(row, 'costo'), 0.0),
            'notas': norm(cell(row, 'notas')),
        })

    if not parsed:
        return None, col_map, 'No se encontraron refacciones validas en el archivo'
    return parsed, col_map, None


def _norm_key(s):
    return ''.join((s or '').strip().lower().split())


def _contar_nuevas_actualizadas(parsed):
    """Para cada item parseado, dice si ya existe (se actualizaria) o es
    nuevo (se agregaria). Tambien cuenta cuantas refacciones actuales NO
    vienen en el archivo (esas se eliminarian). No modifica nada."""
    existing = sb.select('refacciones', select='id,nombre,marca,modelo')
    existing_by_name = {}
    existing_by_marca_modelo = {}
    for e in existing:
        name_key = _norm_key(e['nombre'])
        if name_key and name_key not in existing_by_name:
            existing_by_name[name_key] = e
        mm_key = (_norm_key(e['marca']), _norm_key(e['modelo']))
        if mm_key != ('', '') and mm_key not in existing_by_marca_modelo:
            existing_by_marca_modelo[mm_key] = e

    nuevas, actualizadas = 0, 0
    matched_ids = set()
    for item in parsed:
        name_key = _norm_key(item['nombre'])
        mm_key = (_norm_key(item['marca']), _norm_key(item['modelo']))
        prev = existing_by_name.get(name_key)
        if not prev and mm_key != ('', ''):
            prev = existing_by_marca_modelo.get(mm_key)
        if prev:
            actualizadas += 1
            matched_ids.add(prev['id'])
        else:
            nuevas += 1
    a_eliminar = [e['nombre'] for e in existing if e['id'] not in matched_ids]
    return nuevas, actualizadas, len(existing), a_eliminar


@app.route('/api/refacciones/import-preview', methods=['POST'])
def preview_import_refacciones_excel():
    """Solo LEE el archivo y muestra que pasaria si se importa. No toca
    la base de datos en absoluto."""
    if 'file' not in request.files:
        return jsonify({'error': 'No se recibio ningun archivo'}), 400
    file = request.files['file']
    if not file or not file.filename:
        return jsonify({'error': 'Archivo vacio'}), 400

    parsed, col_map, error = _parse_refacciones_excel(file)
    if error:
        return jsonify({'error': error}), 400

    nuevas, actualizadas, total_actual, a_eliminar_nombres = _contar_nuevas_actualizadas(parsed)

    return jsonify({
        'ok': True,
        'total_en_archivo': len(parsed),
        'total_actual_en_app': total_actual,
        'nuevas': nuevas,
        'actualizadas': actualizadas,
        'eliminadas': len(a_eliminar_nombres),
        'eliminadas_nombres': a_eliminar_nombres[:20],
        'columnas_detectadas': list(col_map.keys()),
        'muestra': parsed[:15],  # primeras filas para mostrar de ejemplo
    })


@app.route('/api/refacciones/import', methods=['POST'])
def import_refacciones_excel():
    if 'file' not in request.files:
        return jsonify({'error': 'No se recibio ningun archivo'}), 400
    file = request.files['file']
    if not file or not file.filename:
        return jsonify({'error': 'Archivo vacio'}), 400

    parsed, col_map, error = _parse_refacciones_excel(file)
    if error:
        return jsonify({'error': error}), 400

    existing = sb.select('refacciones', select='id,nombre,marca,modelo,imagen_url,foto_b64,numero_parte')
    existing_by_name = {}
    existing_by_marca_modelo = {}
    for e in existing:
        name_key = _norm_key(e['nombre'])
        if name_key and name_key not in existing_by_name:
            existing_by_name[name_key] = e
        mm_key = (_norm_key(e['marca']), _norm_key(e['modelo']))
        if mm_key != ('', '') and mm_key not in existing_by_marca_modelo:
            existing_by_marca_modelo[mm_key] = e

    nuevas = 0
    actualizadas = 0
    matched_ids = set()
    for item in parsed:
        name_key = _norm_key(item['nombre'])
        mm_key = (_norm_key(item['marca']), _norm_key(item['modelo']))
        prev = existing_by_name.get(name_key)
        if not prev and mm_key != ('', ''):
            prev = existing_by_marca_modelo.get(mm_key)
        data = {
            'nombre': item['nombre'], 'marca': item['marca'], 'modelo': item['modelo'],
            'categoria': item['categoria'], 'criticidad': item['criticidad'], 'seccion': item['seccion'],
            'cant_min': item['cant_min'], 'stock_actual': item['stock_actual'],
            'tiempo_entrega': item['tiempo_entrega'], 'proveedor': item['proveedor'],
            'ubicacion': item['ubicacion'], 'costo': item['costo'], 'notas': item['notas'],
        }
        if prev:
            # Refaccion ya existente: se actualizan sus datos pero se
            # CONSERVAN foto y numero_parte (no se tocan esos campos).
            sb.update('refacciones', data, return_rows=False, id='eq.' + str(prev['id']))
            actualizadas += 1
            matched_ids.add(prev['id'])
        else:
            sb.insert('refacciones', data, return_rows=False)
            nuevas += 1

    # Las refacciones que YA NO vienen en este archivo se eliminan (para que
    # la lista no acumule sobrantes). Las que si coinciden ya se preservaron
    # arriba con su foto/numero_parte intactos.
    eliminadas = 0
    sobrantes_ids = [e['id'] for e in existing if e['id'] not in matched_ids]
    if sobrantes_ids:
        ids_filter = 'in.(' + ','.join(str(i) for i in sobrantes_ids) + ')'
        borradas = sb.delete('refacciones', id=ids_filter)
        eliminadas = len(borradas) if borradas else 0

    return jsonify({
        'ok': True,
        'importadas': nuevas + actualizadas,
        'nuevas': nuevas,
        'eliminadas': eliminadas,
        'actualizadas': actualizadas,
        'columnas_detectadas': list(col_map.keys()),
    })

@app.route('/api/refacciones/bulk-delete', methods=['POST'])
def bulk_delete_refacciones():
    d = request.json or {}
    ids = d.get('ids') or []
    ids = [int(i) for i in ids if str(i).isdigit()]
    if not ids:
        return jsonify({'error': 'No se recibieron ids validos'}), 400
    ids_filter = 'in.(' + ','.join(str(i) for i in ids) + ')'
    borradas = sb.delete('refacciones', id=ids_filter)
    deleted = len(borradas) if borradas else 0
    return jsonify({'ok': True, 'deleted': deleted})

@app.route('/api/users/change-pin', methods=['POST'])
def change_pin_user():
    d = request.json or {}
    email      = d.get('email','').strip().lower()
    pin_actual = d.get('pin_actual','').strip()
    pin_nuevo  = d.get('pin_nuevo','').strip()
    if not email or not pin_actual or not pin_nuevo:
        return jsonify({'error': 'Email, PIN actual y PIN nuevo son requeridos'}), 400
    if len(pin_nuevo) < 4:
        return jsonify({'error': 'El PIN nuevo debe tener minimo 4 caracteres'}), 400
    rows = sb.select('users', select='id', email='eq.' + email, pin_hash='eq.' + hash_pin(pin_actual))
    if not rows:
        return jsonify({'error': 'Email o PIN actual incorrecto'}), 401
    sb.update('users', {'pin_hash': hash_pin(pin_nuevo)}, return_rows=False, id='eq.' + str(rows[0]['id']))
    return jsonify({'ok': True})

try:
    import openpyxl
    from openpyxl.utils import get_column_letter
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.page import PageMargins
except ImportError:
    os.system("pip install openpyxl -q")
    import openpyxl
    from openpyxl.utils import get_column_letter
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.page import PageMargins

MONTH_COLS = {"ENE":"B","FEB":"C","MAR":"D","ABR":"E","MAY":"F","JUN":"G",
              "JUL":"H","AGO":"I","SEP":"J","OCT":"K","NOV":"L","DIC":"M"}

def _wc(ws, row, col, value, alignment=None):
    cell = ws.cell(row=row, column=col)
    try:
        cell.value = value
    except AttributeError:
        return
    if alignment:
        cell.alignment = alignment

def apply_checklist_data(ws, data):
    SHEET_SIG = {
        'TF 1':45,'TF 2':45,'TF 3':45,'TF 4':45,'TF 5':45,'TF 6':45,'TF 7':45,
        'prensa 1':40,'Prensa 2':40,
        'Suajadora 1':26,'Suajadora 2':26,'Suajadora 5':26,'TCU':26,'Chiller':27,
        'Laminator':37,'Slitter Rewinder':37,'Komatsu OBS45':35,
        'Rotary Press':37,'Prensa PL':32,'IMESA':31,'Single Knife':31,
        'Hojeadora Robust':31,'Gapcutter':30,'Calender K1 Easy':41,
    }
    sheet_name = data.get('sheet', '')
    sig_row = SHEET_SIG.get(sheet_name) or data.get('sig_row')
    cal_row = data.get('cal_data_row')
    max_item_row = (sig_row - 1) if sig_row else 9999

    for item in data.get('items', []):
        row, st, cm = item['row'], item.get('status',''), item.get('comment','')
        if row > max_item_row:
            continue
        _wc(ws, row, 11, '( v )' if st == 'ok' else '(   )')
        _wc(ws, row, 12, '( v )' if st == 'ng' else '(   )')
        if cm:
            _wc(ws, row, 13, cm)

    months = set(data.get('month', []))
    if cal_row:
        for m, col in MONTH_COLS.items():
            _wc(ws, cal_row, ord(col)-ord('A')+1, '( v )' if m in months else '(   )')
        v = data.get('voltaje', {})
        if sheet_name == 'Rotary Press':
            if v.get('l1'):  _wc(ws, cal_row, 14, v['l1'])
            if v.get('vac'): _wc(ws, cal_row, 15, v['vac'])
        else:
            for col_n, key in [(14,'l1'),(15,'l2'),(16,'l3'),(17,'vac')]:
                if v.get(key):
                    _wc(ws, cal_row, col_n, v[key])

    if sig_row:
        tec = data.get('tecnico','_______________')
        fec = data.get('fecha','_______________')
        sup = data.get('supervisor','_______________')
        firma_row = sig_row + 1
        _wc(ws, sig_row, 2,  "Realizo:")
        _wc(ws, sig_row, 8,  "Fecha: " + fec)
        fecha_cell = ws.cell(row=sig_row, column=8)
        fecha_cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        fecha_cell.font = Font(bold=True, color='FFFFFF', size=11)
        fecha_cell.fill = PatternFill(fill_type='solid', fgColor='FF1A5C2A')
        _wc(ws, sig_row, 11, "Supervisor de Produccion:")

        tec_sig = data.get('sigTecnico') or {}
        sup_sig = data.get('sigSupervisor') or {}

        if isinstance(tec_sig, dict) and not tec_sig.get('nombre') and tec and tec != '_______________':
            tec_sig = dict(tec_sig); tec_sig['nombre'] = tec
        if isinstance(sup_sig, dict) and not sup_sig.get('nombre') and sup and sup != '_______________':
            sup_sig = dict(sup_sig); sup_sig['nombre'] = sup

        has_tec = isinstance(tec_sig, dict) and bool(tec_sig.get('nombre')) and bool(tec_sig.get('fecha'))
        has_sup = isinstance(sup_sig, dict) and bool(sup_sig.get('nombre')) and bool(sup_sig.get('fecha'))

        if has_tec or has_sup:
            ws.row_dimensions[firma_row].height = 70
            ws.row_dimensions[firma_row + 1].height = 0  # ocultar fila extra

        def write_pki(col, sig):
            pki_text = (sig.get('nombre','') + "\n"
                "Fecha:    " + sig.get('fecha','') + "\n"
                "Serie:    " + sig.get('serie','') + "\n"
                "Emisor:   AD-PACK Mexico")
            cell = ws.cell(row=firma_row, column=col)
            try:
                cell.value = pki_text
                cell.alignment = Alignment(wrap_text=True, vertical='top', horizontal='center')
                cell.font = Font(name='Calibri', size=10, bold=True, color='FF000000')
            except AttributeError:
                pass

        if has_tec:
            write_pki(2, tec_sig)
        if has_sup:
            write_pki(11, sup_sig)

        # --- UNIFICAR PAGE SETUP en todos los formatos ---
        last_print_row = firma_row  # no incluir fila extra
        start_print_row = 2 if sheet_name.startswith('TF') else 1
        ws.print_area = '$B${}:$Q${}'.format(start_print_row, last_print_row)
        ws.page_setup.orientation = 'portrait'
        if sheet_name == 'Rotary Press':
            ws.page_setup.fitToPage = True
            ws.page_setup.fitToHeight = 1
            ws.page_setup.fitToWidth = 1
        else:
            ws.page_setup.scale = 44
        ws.page_margins = PageMargins(
            left=0.70, right=0.70, top=0.75, bottom=0.75,
            header=0.3, footer=0.3
        )

@app.route('/api/reports', methods=['GET'])
def api_get_reports():
    rows = sb.select('reports', select='data', order='id.desc')
    return jsonify([json.loads(r['data']) for r in rows])

@app.route('/api/reports', methods=['POST'])
def api_save_report():
    r = request.json
    sb.delete('reports', return_rows=False,
              machine_id='eq.' + r.get('machineId',''), fecha='eq.' + r.get('fecha',''))
    sb.insert('reports', {
        'id': r['id'], 'machine_id': r.get('machineId',''),
        'fecha': r.get('fecha',''), 'data': json.dumps(r),
    }, return_rows=False)
    return jsonify({'ok': True})

@app.route('/api/reports/<int:report_id>', methods=['DELETE'])
def api_delete_report(report_id):
    sb.delete('reports', return_rows=False, id='eq.' + str(report_id))
    return jsonify({'ok': True})
@app.route('/api/reports/export', methods=['GET'])
def api_export_reports():
    rows = sb.select('reports', select='data', order='id.desc')
    data = [json.loads(r['data']) for r in rows]
    fname = 'reportes_backup_' + datetime.datetime.now().strftime('%Y%m%d_%H%M%S') + '.json'
    resp = app.response_class(
        response=json.dumps(data, ensure_ascii=False, indent=2),
        status=200, mimetype='application/json'
    )
    resp.headers['Content-Disposition'] = f'attachment; filename="{fname}"'
    return resp

@app.route('/api/reports/import', methods=['POST'])
def api_import_reports():
    reports = request.json
    if not isinstance(reports, list):
        return jsonify({'error': 'Se esperaba una lista'}), 400
    imported = 0
    for r in reports:
        try:
            sb.insert('reports', {
                'id': r['id'], 'machine_id': r.get('machineId',''),
                'fecha': r.get('fecha',''), 'data': json.dumps(r),
            }, on_conflict='id', return_rows=False)
            imported += 1
        except Exception:
            pass
    return jsonify({'ok': True, 'imported': imported})


@app.route('/')
def index():
    return send_file('index.html', mimetype='text/html', max_age=0, conditional=True, last_modified=os.path.getmtime('index.html'))

@app.route('/qr')  # liga directa al modulo Informacion QR; instalable como su propia PWA
def index_qr():
    with open('index.html', encoding='utf-8') as f:
        html = f.read()
    html = (html.replace('href="/manifest-adpack.json"', 'href="/manifest-qr.json"', 1)
                .replace('<title>Sistema ADPACK</title>', '<title>QR AD-PACK</title>', 1)
                .replace('content="Sistema ADPACK"', 'content="QR AD-PACK"', 1))
    resp = app.response_class(html, mimetype='text/html')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp

@app.route('/etiquetas')
@app.route('/etiquetas.html')
def etiquetas():
    return send_file('etiquetas.html', mimetype='text/html', max_age=0, conditional=True, last_modified=os.path.getmtime('etiquetas.html'))

# Sirve archivos estaticos sueltos que viven junto a app.py (imagenes, iconos,
# etc.) para que URLs como /logo-conversion.png funcionen. Solo permite
# extensiones de archivo seguras/esperadas, nunca .py ni archivos de datos.
_EXTENSIONES_ESTATICAS_PERMITIDAS = ('.png', '.jpg', '.jpeg', '.svg', '.ico', '.gif', '.webp')

# Manifests y service workers de las apps instalables (PWA). Se listan por
# nombre exacto (no por extension) para no abrir /_proveedores.json ni otros
# .json de datos que viven junto a app.py.
_ARCHIVOS_PWA_PERMITIDOS = (
    'manifest-adpack.json', 'sw-adpack.js',
    'manifest-qr.json',
    'manifest-etiquetas.json', 'sw-etiquetas.js',
    'manifest-banos.json', 'sw-banos.js',
    'manifest-inicio.json', 'sw-inicio.js',
)

@app.route('/<path:nombre_archivo>')
def servir_estatico(nombre_archivo):
    if nombre_archivo not in _ARCHIVOS_PWA_PERMITIDOS and not nombre_archivo.lower().endswith(_EXTENSIONES_ESTATICAS_PERMITIDAS):
        return jsonify({'error': 'No encontrado'}), 404
    directorio = os.path.dirname(os.path.abspath(__file__))
    ruta_completa = os.path.join(directorio, nombre_archivo)
    if not os.path.isfile(ruta_completa):
        return jsonify({'error': 'No encontrado'}), 404
    return send_from_directory(directorio, nombre_archivo)

@app.route('/generar', methods=['POST'])
def generar():
    try:
        data = request.json
        file_key = data.get('file', 'termoformado')
        template = 'MTTO_Preventivo_Termoformado_2026.xlsx' if file_key == 'termoformado' else 'MTTO_Preventivo_Conversion_2026.xlsx'
        wb = openpyxl.load_workbook(template)
        ws = wb[data['sheet']]
        apply_checklist_data(ws, data)
        for s in [n for n in wb.sheetnames if n != ws.title]:
            del wb[s]
        buf = io.BytesIO()
        wb.save(buf); buf.seek(0)
        fname = "REPORTE_" + data.get('machineId','EQ') + "_" + data.get('fecha','').replace('/','-') + ".xlsx"
        return send_file(buf, as_attachment=True, download_name=fname,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    except Exception as e:
        import traceback; traceback.print_exc()
        return {'error': str(e)}, 500

@app.route('/generar_pdf', methods=['POST'])
def generar_pdf():
    import tempfile, subprocess, shutil
    tmp_dir = tempfile.mkdtemp()
    try:
        data = request.json
        file_key = data.get('file', 'termoformado')
        template = 'MTTO_Preventivo_Termoformado_2026.xlsx' if file_key == 'termoformado' else 'MTTO_Preventivo_Conversion_2026.xlsx'
        wb = openpyxl.load_workbook(template)
        ws = wb[data['sheet']]
        apply_checklist_data(ws, data)
        for s in [s for s in wb.sheetnames if s != ws.title]:
            del wb[s]
        xlsx_path = os.path.join(tmp_dir, 'reporte.xlsx')
        wb.save(xlsx_path)
        result = subprocess.run(
            ['libreoffice', '--headless', '--convert-to', 'pdf', '--outdir', tmp_dir, xlsx_path],
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise RuntimeError("LibreOffice error: " + result.stderr)
        pdf_path = os.path.join(tmp_dir, 'reporte.pdf')
        if not os.path.exists(pdf_path):
            raise RuntimeError("PDF no generado por LibreOffice")
        with open(pdf_path, 'rb') as f:
            pdf_bytes = f.read()
        fname = "REPORTE_" + data.get('machineId','EQ') + "_" + data.get('fecha','').replace('/','-') + ".pdf"
        return send_file(io.BytesIO(pdf_bytes), as_attachment=True, download_name=fname, mimetype='application/pdf')
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _max_numero_work_order():
    rows = sb.select('work_orders', select='numero')
    nums = []
    for r in rows:
        try:
            nums.append(int(r['numero']))
        except (ValueError, TypeError):
            continue
    return max(nums) if nums else 257

@app.route('/api/work-orders', methods=['GET'])
def api_get_work_orders():
    rows = sb.select('work_orders', select='*', order='id.desc')
    return jsonify(rows)

@app.route('/api/work-orders', methods=['POST'])
def api_save_work_order():
    data = request.json
    numero = str(_max_numero_work_order() + 1).zfill(4)
    nueva = sb.insert('work_orders', {
        'numero': numero, 'solicitante': data.get('solicitante',''), 'fecha': data.get('fecha',''),
        'equipo': data.get('equipo',''), 'planta': data.get('planta',''), 'tipo': data.get('tipo',''),
        'estatus': data.get('estatus',''), 'hora_inicio': data.get('hora_inicio',''),
        'hora_termino': data.get('hora_termino',''), 'tiempo_paro': data.get('tiempo_paro',''),
        'descripcion_falla': data.get('descripcion_falla',''), 'actividad_realizada': data.get('actividad_realizada',''),
        'refaccion': data.get('refaccion',''), 'observaciones': data.get('observaciones',''),
        'firma_solicitante': data.get('firma_solicitante',''), 'firma_recibe': data.get('firma_recibe',''),
        'firma_liberacion': data.get('firma_liberacion',''), 'fotos': data.get('fotos','[]'),
    })
    return jsonify({'ok': True, 'id': nueva[0]['id'], 'numero': numero})

@app.route('/api/work-orders/<int:order_id>', methods=['DELETE'])
def api_delete_work_order(order_id):
    sb.delete('work_orders', return_rows=False, id='eq.' + str(order_id))
    return jsonify({'ok': True})

@app.route('/api/work-orders/next-number', methods=['GET'])
def api_next_order_number():
    return jsonify({'numero': str(_max_numero_work_order() + 1).zfill(4)})


# ── RESPUESTA A SOLUCION DE PROBLEMAS PARA MANTENIMIENTO ──────────
# Modulo independiente (no modifica Ordenes de Trabajo). Se llena cuando
# una falla supera el tiempo estimado de MTTR.
@app.route('/api/respuestas-problemas/next-folio', methods=['GET'])
def api_next_folio_rsp():
    rows = sb.select('respuestas_problemas', select='folio')
    nums = []
    for r in rows:
        try:
            nums.append(int((r['folio'] or '').replace('RSP-', '')))
        except (ValueError, TypeError):
            continue
    next_num = (max(nums) if nums else 0) + 1
    return jsonify({'folio': 'RSP-' + str(next_num).zfill(4)})

@app.route('/api/respuestas-problemas', methods=['GET'])
def api_get_respuestas_problemas():
    rows = sb.select('respuestas_problemas', select='*', order='id.desc')
    return jsonify(rows)

@app.route('/api/respuestas-problemas', methods=['POST'])
def api_create_respuesta_problema():
    d = request.json or {}
    nueva = sb.insert('respuestas_problemas', {
        'folio': d.get('folio',''), 'fecha': d.get('fecha',''), 'equipo': d.get('equipo',''),
        'seccion': d.get('seccion',''), 'descripcion_falla': d.get('descripcion_falla',''),
        'hora_inicio': d.get('hora_inicio',''), 'mttr_estimado': d.get('mttr_estimado',''),
        'tiempo_real': d.get('tiempo_real',''), 'areas_notificadas': d.get('areas_notificadas',''),
        'acciones_tomadas': d.get('acciones_tomadas',''), 'causa_raiz': d.get('causa_raiz',''),
        'tiempo_total_paro': d.get('tiempo_total_paro',''), 'elaboro': d.get('elaboro',''),
    })
    return jsonify({'ok': True, 'id': nueva[0]['id']})

@app.route('/api/respuestas-problemas/<int:rid>', methods=['DELETE'])
def api_delete_respuesta_problema(rid):
    sb.delete('respuestas_problemas', return_rows=False, id='eq.' + str(rid))
    return jsonify({'ok': True})

@app.route('/api/respuestas-problemas/<int:rid>/pdf', methods=['GET'])
def api_pdf_respuesta_problema(rid):
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_LEFT, TA_CENTER

    rows = sb.select('respuestas_problemas', select='*', id='eq.' + str(rid))
    r = rows[0] if rows else None
    if not r:
        return jsonify({'error': 'No encontrado'}), 404

    GREEN_DARK = colors.HexColor('#1F5C2E')
    WHITE = colors.white
    GRAY = colors.HexColor('#F5F5F5')

    def ps(size=9, bold=False, align=TA_LEFT):
        return ParagraphStyle('x', fontSize=size, leading=size+3,
                              fontName='Helvetica-Bold' if bold else 'Helvetica', alignment=align)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=letter, leftMargin=18*mm, rightMargin=18*mm, topMargin=14*mm, bottomMargin=14*mm)
    W = letter[0] - 36*mm
    story = []
    t = Table([[Paragraph('RESPUESTA A SOLUCIÓN DE PROBLEMAS PARA MANTENIMIENTO', ps(13, True, TA_CENTER))]], colWidths=[W])
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_DARK),('TEXTCOLOR',(0,0),(-1,-1),WHITE),
                           ('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
    story.append(t)
    story.append(Spacer(1,4*mm))

    campos = [
        ('Folio', r['folio']), ('Fecha', r['fecha']), ('Equipo', r['equipo']), ('Sección/Área', r['seccion']),
        ('Descripción de la falla', r['descripcion_falla']), ('Hora de inicio del paro', r['hora_inicio']),
        ('MTTR estimado', r['mttr_estimado']), ('Tiempo real transcurrido', r['tiempo_real']),
        ('Áreas notificadas', r['areas_notificadas']), ('Acciones tomadas', r['acciones_tomadas']),
        ('Causa raíz identificada', r['causa_raiz']), ('Tiempo total de paro', r['tiempo_total_paro']),
        ('Elaboró', r['elaboro']),
    ]
    tdata = [[Paragraph(k, ps(9,True)), Paragraph(str(v or ''), ps(9))] for k, v in campos]
    dt = Table(tdata, colWidths=[W*0.32, W*0.68])
    dt.setStyle(TableStyle([
        ('GRID',(0,0),(-1,-1),0.4,colors.HexColor('#BDBDBD')),
        ('BACKGROUND',(0,0),(0,-1),GRAY),
        ('VALIGN',(0,0),(-1,-1),'TOP'),
        ('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6),
        ('LEFTPADDING',(0,0),(-1,-1),8),
    ]))
    story.append(dt)
    doc.build(story)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"{r['folio'] or 'RSP'}.pdf", mimetype='application/pdf')


@app.route('/version')
def version():
    return jsonify({'commit': 'a1f9c33', 'fix': 'unified_page_setup_all_formats'})


# ── PDF ORDEN DE TRABAJO ──────────────────────────────────────────
@app.route('/api/work-orders/<int:order_id>/pdf')
def api_orden_pdf(order_id):
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import cm, mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfgen import canvas as pdfcanvas
    import io, json, base64

    rows = sb.select('work_orders', select='*', id='eq.' + str(order_id))
    o = rows[0] if rows else None
    if not o: return jsonify({'error':'not found'}),404

    buf = io.BytesIO()
    W, H = letter  # 612 x 792 pts
    c = pdfcanvas.Canvas(buf, pagesize=letter)

    GREEN = colors.HexColor('#1b5e20')
    RED   = colors.HexColor('#c62828')
    LGRAY = colors.HexColor('#f5f5f5')
    BLACK = colors.black

    margin = 1.5*cm
    w = W - 2*margin
    y = H - margin

    def line(y): c.setStrokeColor(colors.HexColor('#cccccc')); c.line(margin, y, margin+w, y)
    def chk(val, opt): return '[v]' if val==opt else '[ ]'
    def txt(t,x,yy,size=9,bold=False,color=BLACK):
        c.setFont('Helvetica-Bold' if bold else 'Helvetica', size)
        c.setFillColor(color)
        c.drawString(x,yy,str(t or ''))

    # ── BORDER ──
    c.setStrokeColor(GREEN); c.setLineWidth(2)
    c.rect(margin-2, margin-2, w+4, H-2*margin+4)

    # ── HEADER ──
    y -= 0.3*cm
    # AD-PACK box
    c.setStrokeColor(GREEN); c.setLineWidth(1.5)
    c.rect(margin+2, y-1.2*cm, 2.8*cm, 1.4*cm)
    c.setFont('Helvetica-Bold',14); c.setFillColor(GREEN)
    c.drawString(margin+8, y-0.5*cm, 'ad')
    c.setFont('Helvetica-Bold',9)
    c.drawString(margin+6, y-0.9*cm, 'AD-PACK')

    # Title
    c.setFont('Helvetica-Bold',14); c.setFillColor(GREEN)
    c.drawCentredString(W/2, y-0.3*cm, 'ORDEN DE TRABAJO PARA MANTENIMIENTO')

    # OT Number
    c.setFont('Helvetica-Bold',22); c.setFillColor(RED)
    c.drawRightString(margin+w-2, y-0.5*cm, str(o['numero']))

    y -= 1.6*cm
    c.setStrokeColor(GREEN); c.setLineWidth(1.5)
    c.line(margin, y, margin+w, y)
    y -= 0.1*cm

    # ── ROW 1: Solicitante / Fecha / Equipo ──
    y -= 0.55*cm
    txt('SOLICITANTE:', margin+2, y, 8, True)
    txt(o['solicitante'] or '', margin+2.5*cm, y, 9)
    txt('FECHA:', margin+w*0.55, y, 8, True)
    txt(o['fecha'] or '', margin+w*0.55+1.5*cm, y, 9)
    txt('EQUIPO:', margin+w*0.75, y, 8, True)
    txt(o['equipo'] or '', margin+w*0.75+1.5*cm, y, 9)
    c.setStrokeColor(LGRAY); c.line(margin, y-3, margin+w, y-3)

    # ── ROW 2: Planta / Tipo / Estatus ──
    y -= 0.7*cm
    txt('PLANTA:', margin+2, y, 8, True)
    txt(chk(o['planta'],'TERMOFORMADO')+' TERMOFORMADO', margin+1.8*cm, y, 9)
    txt(chk(o['planta'],'CONVERSIÓN')+' CONVERSIÓN', margin+5.5*cm, y, 9)
    txt('TIPO:', margin+w*0.48, y, 8, True)
    txt(chk(o['tipo'],'CORRECTIVO')+' CORRECTIVO', margin+w*0.48+1*cm, y, 9)
    txt(chk(o['tipo'],'PREVENTIVO')+' PREVENTIVO', margin+w*0.67, y, 9)
    txt('ESTATUS:', margin+w*0.83, y, 8, True)
    txt(chk(o['estatus'],'CERRADA')+' CERRADA', margin+w*0.83+1.5*cm, y, 9)
    y -= 0.4*cm
    txt(chk(o['estatus'],'ABIERTA')+' ABIERTA', margin+w*0.83+1.5*cm, y, 9)
    c.setStrokeColor(LGRAY); c.line(margin, y-3, margin+w, y-3)

    # ── ROW 3: Horas ──
    y -= 0.7*cm
    txt('HORA DE INICIO:', margin+2, y, 8, True)
    txt(o['hora_inicio'] or '_____', margin+3*cm, y, 10, True)
    txt('HORA DE TÉRMINO:', margin+w*0.35, y, 8, True)
    txt(o['hora_termino'] or '_____', margin+w*0.35+3.5*cm, y, 10, True)
    txt('TIEMPO DE PARO:', margin+w*0.67, y, 8, True)
    txt(o['tiempo_paro'] or '_____', margin+w*0.67+3*cm, y, 10, True, RED)
    c.setStrokeColor(GREEN); c.setLineWidth(1)
    y -= 0.3*cm; c.line(margin, y, margin+w, y)

    def text_box(label, value, yy, height=2.2*cm):
        c.setStrokeColor(BLACK); c.setLineWidth(0.5)
        c.rect(margin, yy-height, w, height)
        txt(label+':', margin+4, yy-0.35*cm, 8, True)
        if value:
            # wrap text
            from reportlab.pdfbase.pdfmetrics import stringWidth
            words = str(value).split()
            line_txt = ''; line_y = yy-0.7*cm; max_w = w-10
            for word in words:
                test = line_txt+(' ' if line_txt else '')+word
                if stringWidth(test,'Helvetica',9) < max_w:
                    line_txt = test
                else:
                    if line_txt: c.setFont('Helvetica',9); c.setFillColor(BLACK); c.drawString(margin+4, line_y, line_txt)
                    line_txt = word; line_y -= 0.45*cm
            if line_txt: c.setFont('Helvetica',9); c.setFillColor(BLACK); c.drawString(margin+4, line_y, line_txt)
        return yy - height - 0.2*cm

    y -= 0.1*cm
    y = text_box('DESCRIPCIÓN DE LA FALLA', o.get('descripcion_falla',''), y, 2.5*cm)
    y = text_box('ACTIVIDAD REALIZADA', o.get('actividad_realizada',''), y, 2.5*cm)
    y = text_box('REFACCIÓN UTILIZADA', o.get('refaccion',''), y, 1.8*cm)
    y = text_box('OBSERVACIONES', o.get('observaciones',''), y, 1.6*cm)

    # ── FOTOS ──
    try:
        imgs = json.loads(o.get('fotos','[]'))
        if imgs:
            y -= 0.2*cm
            txt('EVIDENCIA FOTOGRÁFICA ('+str(len(imgs))+')', margin+2, y, 8, True, GREEN)
            y -= 0.2*cm
            ix = margin
            for b64 in imgs[:5]:
                if ',' in b64: b64 = b64.split(',')[1]
                img_buf = io.BytesIO(base64.b64decode(b64))
                img = Image(img_buf, width=2.5*cm, height=2.5*cm)
                img.drawOn(c, ix, y-2.7*cm)
                ix += 2.7*cm
            y -= 3*cm
    except: pass

    # ── FIRMAS ──
    y -= 0.5*cm
    sig_w = w/3
    def draw_sig(label, data, sx):
        sd = None
        try:
            if data: sd = json.loads(data)
        except: pass
        c.setStrokeColor(BLACK); c.setLineWidth(0.8)
        c.line(sx+0.5*cm, y, sx+sig_w-0.5*cm, y)
        if sd and sd.get('nombre'):
            txt(sd['nombre'], sx+0.5*cm, y+0.15*cm, 7, True, GREEN)
            txt('✓ FIRMA ELECTRÓNICA VÁLIDA', sx+0.5*cm, y-0.35*cm, 6, False, GREEN)
            txt('CERT: '+str(sd.get('certCode','')), sx+0.5*cm, y-0.65*cm, 6)
            txt(str(sd.get('timestamp','')), sx+0.5*cm, y-0.9*cm, 6)
        c.setFont('Helvetica-Bold',8); c.setFillColor(BLACK)
        c.drawCentredString(sx+sig_w/2, y-1.3*cm, label)

    draw_sig('SOLICITANTE', o.get('firma_solicitante'), margin)
    draw_sig('RECIBE ORDEN DE TRABAJO', o.get('firma_recibe'), margin+sig_w)
    draw_sig('LIBERACIÓN DE PRODUCCIÓN', o.get('firma_liberacion'), margin+2*sig_w)

    # Footer
    c.setFont('Helvetica',7); c.setFillColor(colors.HexColor('#999999'))
    c.drawRightString(margin+w, margin+0.3*cm, 'A9.F4 Rev. 01')

    c.save()
    buf.seek(0)
    from flask import send_file
    return send_file(buf, mimetype='application/pdf',
                     download_name=f'OT-{o["numero"]}.pdf',
                     as_attachment=False)

# ══════════════════════════════════════════════════════════
#  REQUISICIONES DE COMPRA
# ══════════════════════════════════════════════════════════

def init_req_db():
    pass  # tabla 'requisiciones' creada por schema.sql en Supabase Studio

init_req_db()

@app.route('/api/requisiciones', methods=['GET'])
def get_requisiciones():
    try:
        rows = sb.select('requisiciones', select='data', order='folio.desc')
        return jsonify([json.loads(r['data']) for r in rows])
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/requisiciones/descripciones', methods=['GET'])
def get_requisiciones_descripciones():
    try:
        rows = sb.select('requisiciones', select='data')
        vistas = set()
        for r in rows:
            o = json.loads(r['data'])
            for it in (o.get('items') or []):
                desc = (it.get('descripcion') or '').strip()
                if desc:
                    vistas.add(desc)
        return jsonify(sorted(vistas))
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/requisiciones', methods=['POST'])
def save_requisicion():
    d = request.json
    if d.get('id'):
        existing = sb.select('requisiciones', select='folio,data', id='eq.' + d['id'])
        folio = existing[0]['folio'] if existing else None
        if existing:
            try:
                previo = json.loads(existing[0]['data'] or '{}')
            except ValueError:
                previo = {}
            # Campos que no vienen del formulario: los pone el servidor o Compras
            for campo in ('creado', 'mayor_10000', 'fecha_compromiso'):
                if not d.get(campo) and previo.get(campo):
                    d[campo] = previo[campo]
    else:
        folio = None
    # Momento exacto de creacion (UTC) para medir el tiempo estandar de atencion
    if not d.get('creado'):
        d['creado'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    if not folio:
        # En servicio planta el alcance es opcional
        if d.get('servicio') in ('Máquina', 'Proyecto') and not (d.get('alcance') or '').strip():
            return jsonify({'ok': False, 'error': 'Falta la descripción del alcance'}), 400
        if d.get('servicio') in ('Máquina', 'Proyecto'):
            at = d.get('alcance_trabajo') if isinstance(d.get('alcance_trabajo'), dict) else {}
            if not (at.get('proyecto') or '').strip() or not (at.get('especificaciones') or '').strip():
                return jsonify({'ok': False, 'error': 'Falta el Alcance de Trabajo (proyecto y especificaciones)'}), 400
            at['imagenes'] = archivos_validos(at.get('imagenes'))[:6]
            d['alcance_trabajo'] = at
        for _i, _it in enumerate(d.get('items') or [], 1):
            if not str((_it or {}).get('unidad') or '').strip():
                return jsonify({'ok': False, 'error': 'Falta la unidad del artículo %d' % _i}), 400
        if d.get('tipo_doc') != 'cotizacion' and not (d.get('email_revisor') or '').strip():
            u = sb.select('users', select='cargo', email='eq.' + (d.get('solicitante_email') or '').strip().lower())
            cargo = (u[0].get('cargo') or '') if u else ''
            if cargo == 'Compras':
                # Las requisiciones de Compras las supervisa Direccion
                aj = sb.select('ajustes', select='valor', clave='eq.email_presidenta')
                d['email_revisor'] = (aj[0].get('valor') or '').strip() if aj else ''
            if not d.get('email_revisor') and cargo != 'Dirección/Presidencia':
                return jsonify({'ok': False, 'error': 'Elige quién va a revisar la requisición (supervisor)'}), 400
        # El solicitante no puede ser su propio revisor
        if (d.get('tipo_doc') != 'cotizacion' and (d.get('email_revisor') or '').strip()
                and (d.get('email_revisor') or '').strip().lower() == (d.get('solicitante_email') or '').strip().lower()):
            return jsonify({'ok': False, 'error': 'No puedes revisar tu propia requisición; elige a otra persona'}), 400
        # En una requisicion nueva, "Revisó" solo puede venir firmado por el revisor asignado
        _f = d.get('firmas') if isinstance(d.get('firmas'), dict) else {}
        _rev = _f.get('reviso')
        if (d.get('tipo_doc') != 'cotizacion' and isinstance(_rev, dict) and not _rev.get('no_requerida')
                and (_rev.get('email') or '').strip().lower() != (d.get('email_revisor') or '').strip().lower()):
            _f['reviso'] = None
        todas = sb.select('requisiciones', select='folio')
        max_folio = max((r['folio'] or 0) for r in todas) if todas else 0
        folio = max_folio + 1
        d['id'] = d.get('id') or (str(folio).zfill(4))
    d['folio'] = folio
    # Requisicion generada desde una solicitud de cotizacion: se traen sus cotizaciones
    origen_id = (d.get('origen_cot_id') or '').strip()
    if origen_id and d.get('tipo_doc') != 'cotizacion' and not d.get('cotizaciones'):
        try:
            orig = sb.select('requisiciones', select='data', id='eq.' + origen_id)
            od = json.loads(orig[0]['data']) if orig else {}
            if od.get('tipo_doc') == 'cotizacion' and (od.get('autorizacion_cot') or {}).get('estado') == 'autorizada':
                d['cotizaciones'] = od.get('cotizaciones') or []
                d['origen_cot_folio'] = folio_prefijo(od) + str(od.get('folio') or 0).zfill(4)
        except Exception:
            pass
    # Solicitud de cotizacion: no la autoriza el supervisor, con la firma del solicitante va directo a Compras
    if d.get('tipo_doc') == 'cotizacion':
        if not isinstance(d.get('firmas'), dict):
            d['firmas'] = {}
        rev = d['firmas'].get('reviso')
        if not (isinstance(rev, dict) and rev.get('estado') == 'aprobado'):
            rea = d['firmas'].get('realizo')
            d['firmas']['reviso'] = {
                'nombre': 'No requerida', 'email': '', 'estado': 'aprobado', 'no_requerida': True,
                'fecha': (rea.get('fecha') or '') if isinstance(rea, dict) else '',
                'serie': 'N/A', 'comentario': 'Solicitud de cotización: va directo a Compras',
            }
    sb.insert('requisiciones', {
        'id': d['id'], 'folio': folio, 'fecha': d.get('fecha',''), 'solicitante': d.get('solicitante',''),
        'planta': d.get('planta',''), 'departamento': d.get('departamento',''), 'tipo': d.get('tipo','Normal'),
        'data': json.dumps(d, ensure_ascii=False),
    }, upsert=True, on_conflict='id', return_rows=False)
    def avisar_etapa(o, folio, destinatario, etapa_texto):
        destinatario = (destinatario or '').strip()
        if not destinatario:
            return False, None
        folio_txt = folio_prefijo(o) + str(folio).zfill(4)
        base_url = BASE_URL_PUBLICO
        link = base_url + '/?req=' + str(o.get('id') or '')
        cuerpo = (
            '<p>Hola,</p>'
            '<p>La ' + doc_nombre(o).lower() + ' <b>' + folio_txt + '</b> necesita que ' + etapa_texto + '.</p>'
            + (_mayor_10000_html(o) if destinatario.lower() == (o.get('email_aprobador') or '').strip().lower() else '')
            + _justificacion_html(o) +
            '<p><b>Solicitante:</b> ' + (o.get('solicitante') or '-') + '<br>'
            '<b>Planta:</b> ' + (o.get('planta') or '-') + '<br>'
            '<b>Departamento:</b> ' + (o.get('departamento') or '-') + '<br>'
            '<b>Tipo:</b> ' + (o.get('tipo') or 'Normal') + '</p>'
            + _tabla_items_html(o) +
            '<p>Entra al sistema para revisarla y firmarla: <a href="' + link + '">' + link + '</a></p>'
        )
        ok, err = enviar_correo(
            destinatario, doc_nombre(o) + ' ' + folio_txt + ' pendiente', cuerpo,
            nombre_remitente=o.get('solicitante') or None,
            responder_a=o.get('solicitante_email') or None,
        )
        alterno = aprobadores_alternos().get(destinatario.lower())
        if alterno and destinatario.lower() != (o.get('solicitante_email') or '').strip().lower():
            enviar_correo(
                alterno, doc_nombre(o) + ' ' + folio_txt + ' pendiente (eres alterno de ' + destinatario + ')', cuerpo,
                nombre_remitente=o.get('solicitante') or None,
                responder_a=o.get('solicitante_email') or None,
            )
        return ok, err

    firmas_iniciales = d.get('firmas') or {}
    etapa_labels_ini = {'reviso': 'tu supervisor', 'aprobo': 'Compras', 'presidenta': 'Dirección'}
    rechazo_key = next((k for k in ('reviso', 'aprobo', 'presidenta')
                         if isinstance(firmas_iniciales.get(k), dict) and firmas_iniciales[k].get('estado') == 'rechazado'), None)
    if rechazo_key:
        aviso_enviado, aviso_error = avisar_etapa(d, folio, d.get('solicitante_email'), 'fue RECHAZADA por ' + etapa_labels_ini.get(rechazo_key, rechazo_key))
        estado_actual = 'Rechazada por ' + etapa_labels_ini.get(rechazo_key, rechazo_key)
    else:
        reviso_ya_firmado = isinstance(firmas_iniciales.get('reviso'), dict) and firmas_iniciales['reviso'].get('estado') == 'aprobado'
        if reviso_ya_firmado:
            aviso_enviado, aviso_error = avisar_etapa(d, folio, d.get('email_aprobador'), 'la cotices y apruebes (Compras)' if d.get('tipo_doc') != 'cotizacion' else 'la cotices (Compras)')
            estado_actual = 'Pendiente de aprobación por Compras'
        else:
            aviso_enviado, aviso_error = avisar_etapa(d, folio, d.get('email_revisor'), 'la revises')
            estado_actual = 'Pendiente de revisión por tu supervisor'

    # Confirmacion al solicitante de que su requisicion se registro, con el estado actual.
    if d.get('solicitante_email'):
        folio_txt = folio_prefijo(d) + str(folio).zfill(4)
        base_url = BASE_URL_PUBLICO
        link = base_url + '/?req=' + str(d['id'])
        cuerpo_confirmacion = (
            '<p>Hola ' + (d.get('solicitante') or '') + ',</p>'
            '<p>Tu ' + doc_nombre(d).lower() + ' <b>' + folio_txt + '</b> se registró correctamente.</p>'
            + _justificacion_html(d) +
            '<p><b>Estado actual:</b> ' + estado_actual + '</p>'
            + _tabla_items_html(d) +
            '<p>Puedes darle seguimiento aquí: <a href="' + link + '">' + link + '</a></p>'
        )
        enviar_correo(d['solicitante_email'], 'Confirmación ' + folio_txt + ' — ' + estado_actual, cuerpo_confirmacion)

    return jsonify({'ok': True, 'id': d['id'], 'folio': folio, 'aviso_enviado': aviso_enviado, 'aviso_error': aviso_error})

def avisar_compra_al_solicitante(o, rid, numero, caja_chica=False):
    """Al registrar PO (o caja chica) se avisa a quien pidio, para que marque lo recibido."""
    destinatario = (o.get('solicitante_email') or '').strip()
    if not destinatario:
        return
    folio_txt = folio_prefijo(o) + str(o.get('folio') or 0).zfill(4)
    link = BASE_URL_PUBLICO + '/?req=' + str(rid)
    como = 'se compró por caja chica' if caja_chica else 'ya tiene orden de compra <b>' + html_escape(numero) + '</b>'
    cuerpo = (
        '<p>Hola ' + html_escape(o.get('solicitante') or '') + ',</p>'
        '<p>Tu requisición <b>' + folio_txt + '</b> ' + como + '.</p>'
        + _tabla_items_html(o) +
        '<p>Cuando te llegue el material, entra al sistema y marca cada artículo como <b>Recibido</b>: '
        '<a href="' + link + '">' + link + '</a></p>'
    )
    try:
        enviar_correo(destinatario, 'Requisición ' + folio_txt + ' — ' + ('comprada por caja chica' if caja_chica else 'PO ' + numero),
                      cuerpo)
    except Exception:
        pass

def avisar_recepcion_a_compras(o, rid):
    """El solicitante ya marco como recibidos todos los articulos: aviso a Compras."""
    destinatario = email_compras_de(o)
    if not destinatario:
        return
    folio_txt = folio_prefijo(o) + str(o.get('folio') or 0).zfill(4)
    link = BASE_URL_PUBLICO + '/?req=' + str(rid)
    filas = ''.join(
        '<tr><td style="border:1px solid #ddd;padding:5px">' + html_escape(str(it.get('cantidad') or '')) + ' '
        + html_escape(it.get('unidad') or '') + '</td><td style="border:1px solid #ddd;padding:5px">'
        + html_escape(it.get('descripcion') or '') + '</td><td style="border:1px solid #ddd;padding:5px">'
        + html_escape((it.get('recibido') or {}).get('fecha') or '') + '</td></tr>'
        for it in (o.get('items') or []) if isinstance(it, dict) and (it.get('cantidad') or it.get('descripcion')))
    pos = ', '.join(p.get('numero') or '' for p in (o.get('pos') or []))
    cuerpo = (
        '<p>Hola,</p><p><b>' + html_escape(o.get('solicitante') or 'El solicitante') + '</b> confirmó que ya recibió '
        'todo el material de la requisición <b>' + folio_txt + '</b>' + (' (PO: ' + html_escape(pos) + ')' if pos else '') + '.</p>'
        '<table style="border-collapse:collapse;width:100%;font-size:13px">'
        '<tr style="background:#e8f5e9"><th style="border:1px solid #ddd;padding:5px;text-align:left">Cantidad</th>'
        '<th style="border:1px solid #ddd;padding:5px;text-align:left">Descripción</th>'
        '<th style="border:1px solid #ddd;padding:5px;text-align:left">Recibido</th></tr>' + filas + '</table>'
        '<p>Ver en el sistema: <a href="' + link + '">' + link + '</a></p>'
    )
    try:
        enviar_correo(destinatario, 'Requisición ' + folio_txt + ' — material recibido completo', cuerpo,
                      nombre_remitente=o.get('solicitante') or None)
    except Exception:
        pass

def estado_entrega(o):
    """(recibidos, total) de los articulos de la requisicion."""
    reales = [it for it in (o.get('items') or []) if isinstance(it, dict) and (it.get('cantidad') or it.get('descripcion'))]
    return sum(1 for it in reales if it.get('recibido')), len(reales)

def falta_entrega(o):
    """Ya hay PO pero el solicitante todavia no marca todo como recibido."""
    if o.get('tipo_doc') == 'cotizacion' or not (o.get('pos') or o.get('po_numero')):
        return False
    recibidos, total = estado_entrega(o)
    return total > 0 and recibidos < total

def folio_prefijo(o):
    """Prefijo del folio: COT- para solicitud de cotizacion, REQ- para requisicion."""
    return 'COT-' if (o or {}).get('tipo_doc') == 'cotizacion' else 'REQ-'

def doc_nombre(o):
    return 'Solicitud de cotización' if (o or {}).get('tipo_doc') == 'cotizacion' else 'Requisición'

def email_compras_de(o):
    """Correo de Compras de la requisicion. Si no se guardo email_aprobador, se toma de quien firmo como Compras."""
    firma = (o.get('firmas') or {}).get('aprobo')
    return (o.get('email_aprobador') or (firma.get('email') if isinstance(firma, dict) else '') or '').strip().lower()

# Consecutivo de las PO que genera el sistema (solo cuenta las generadas aqui,
# no los numeros capturados a mano). La ultima PO del sistema anterior fue la
# PO357, por eso se arranca en 358.
PO_FOLIO_INICIAL = 358

def siguiente_folio_po():
    mayor = PO_FOLIO_INICIAL - 1
    for r in sb.select('requisiciones', select='data'):
        try:
            o = json.loads(r['data'])
        except Exception:
            continue
        for p in (o.get('pos') or []):
            if not p.get('generada'):
                continue
            m = re.match(r'^\s*PO\s*-?\s*(\d+)\s*$', str(p.get('numero') or ''), re.I)
            if m:
                mayor = max(mayor, int(m.group(1)))
    return 'PO' + str(mayor + 1)

@app.route('/api/po/siguiente-folio', methods=['GET'])
def api_po_siguiente_folio():
    return jsonify({'folio': siguiente_folio_po()})

def _num(v):
    try:
        return float(str(v).replace(',', '').replace('$', '').strip() or 0)
    except ValueError:
        return 0.0

@app.route('/api/requisicion/<rid>/po', methods=['POST'])
def registrar_po_requisicion(rid):
    d = request.json or {}
    po_numero = (d.get('po_numero') or '').strip()
    po_link = normalizar_link(d.get('po_link'))
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    partidas_in = d.get('partidas') if isinstance(d.get('partidas'), list) else None
    if not po_numero and partidas_in is None:
        return jsonify({'ok': False, 'error': 'Falta el No. de PO'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede registrar la compra'}), 403
    if o.get('tipo_doc') == 'cotizacion':
        return jsonify({'ok': False, 'error': 'Una solicitud de cotización no lleva orden de compra: conviértela en requisición de compra'}), 400
    if any(p.get('caja_chica') for p in (o.get('pos') or [])):
        return jsonify({'ok': False, 'error': 'Esta requisición ya se compró por caja chica: no lleva PO'}), 400
    if not (isinstance(o.get('firmas'), dict) and isinstance(o['firmas'].get('presidenta'), dict) and o['firmas']['presidenta'].get('estado') == 'aprobado'):
        return jsonify({'ok': False, 'error': 'La requisición todavía no tiene el visto bueno de Dirección'}), 400
    if not isinstance(o.get('pos'), list):
        o['pos'] = []
    po = {'numero': po_numero, 'link': po_link,
          'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M'),
          'creado': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')}
    if partidas_in is not None:
        # PO generada en el sistema (formato "Orden de Compra" para imprimir y mandar al proveedor)
        partidas = []
        for p in partidas_in:
            cant = _num(p.get('cantidad'))
            precio = _num(p.get('precio'))
            desc = (p.get('descripcion') or '').strip()
            if not desc and not cant:
                continue
            partidas.append({'cantidad': cant, 'unidad': (p.get('unidad') or '').strip(),
                             'codigo': (p.get('codigo') or '').strip(), 'descripcion': desc,
                             'precio': precio})
        sin_precio = [p['descripcion'] or '(sin descripción)' for p in partidas if p['precio'] <= 0 or p['cantidad'] <= 0]
        if sin_precio:
            return jsonify({'ok': False, 'error': 'Falta precio o cantidad en: ' + ', '.join(sin_precio)}), 400
        if not partidas:
            return jsonify({'ok': False, 'error': 'La PO no tiene partidas'}), 400
        proveedor = (d.get('proveedor_nombre') or '').strip()
        if not proveedor:
            return jsonify({'ok': False, 'error': 'Falta el nombre del proveedor'}), 400
        if not po_numero:
            po_numero = siguiente_folio_po()
        if any((p.get('numero') or '').strip().upper() == po_numero.upper() for p in o['pos']):
            return jsonify({'ok': False, 'error': 'Ya existe la ' + po_numero + ' en esta requisición'}), 400
        po.update({
            'numero': po_numero, 'generada': True,
            'proveedor_nombre': proveedor,
            'proveedor_rfc': (d.get('proveedor_rfc') or '').strip().upper(),
            'metodo_pago': (d.get('metodo_pago') or 'PUE-PAGO EN UNA SOLA EXHIBICIÓN').strip(),
            'forma_pago': (d.get('forma_pago') or '03-TRANSFERENCIA ELECTRÓNICA DE FONDOS').strip(),
            'moneda': (d.get('moneda') or 'MXN-PESO MEXICANO').strip(),
            'tipo_cambio': _num(d.get('tipo_cambio')),
            'fecha_elaboracion': ahora_mx().strftime('%d/%m/%Y'),
            'fecha_vencimiento': (d.get('fecha_vencimiento') or '').strip(),
            'iva_pct': _num(d.get('iva_pct') if d.get('iva_pct') not in (None, '') else 16),
            'observaciones': (d.get('observaciones') or '').strip(),
            'referencia': (d.get('referencia') or '').strip(),
            'partidas': partidas,
            'elaboro_email': firmante_email,
        })
    o['pos'].append(po)
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    avisar_compra_al_solicitante(o, rid, po['numero'])
    return jsonify({'ok': True, 'numero': po['numero'], 'indice': len(o['pos']) - 1})

# Datos fijos del emisor de las ordenes de compra (encabezado del formato)
PO_EMISOR = {
    'nombre': 'ROSA MARIA HERRERA SOLTERO',
    'rfc': 'HESR651207SS2',
    'direccion': 'PROLONGACION TEPEZALA #313, EL PLATEADO, C.P. 20137, AGUASCALIENTES, AGUASCALIENTES, AGUASCALIENTES, MÉXICO.',
    'regimen': 'RÉGIMEN FISCAL: 612-PERSONAS FÍSICAS CON ACTIVIDADES EMPRESARIALES Y PROFESIONALES',
}

def numero_a_letras(n):
    unidades = ['', 'UN', 'DOS', 'TRES', 'CUATRO', 'CINCO', 'SEIS', 'SIETE', 'OCHO', 'NUEVE', 'DIEZ',
                'ONCE', 'DOCE', 'TRECE', 'CATORCE', 'QUINCE', 'DIECISEIS', 'DIECISIETE', 'DIECIOCHO', 'DIECINUEVE',
                'VEINTE', 'VEINTIUN', 'VEINTIDOS', 'VEINTITRES', 'VEINTICUATRO', 'VEINTICINCO', 'VEINTISEIS',
                'VEINTISIETE', 'VEINTIOCHO', 'VEINTINUEVE']
    decenas = ['', '', '', 'TREINTA', 'CUARENTA', 'CINCUENTA', 'SESENTA', 'SETENTA', 'OCHENTA', 'NOVENTA']
    centenas = ['', 'CIENTO', 'DOSCIENTOS', 'TRESCIENTOS', 'CUATROCIENTOS', 'QUINIENTOS', 'SEISCIENTOS',
                'SETECIENTOS', 'OCHOCIENTOS', 'NOVECIENTOS']

    def menor_mil(x):
        if x == 0:
            return ''
        if x == 100:
            return 'CIEN'
        c, r = divmod(x, 100)
        partes = [centenas[c]] if c else []
        if r < 30:
            if r:
                partes.append(unidades[r])
        else:
            dd, u = divmod(r, 10)
            partes.append(decenas[dd] + (' Y ' + unidades[u] if u else ''))
        return ' '.join(partes)

    enteros = int(n)
    centavos = int(round((n - enteros) * 100))
    if centavos == 100:
        enteros, centavos = enteros + 1, 0
    if enteros == 0:
        texto = 'CERO'
    else:
        millones, resto = divmod(enteros, 1000000)
        miles, cientos = divmod(resto, 1000)
        partes = []
        if millones:
            partes.append('UN MILLON' if millones == 1 else menor_mil(millones) + ' MILLONES')
        if miles:
            partes.append('MIL' if miles == 1 else menor_mil(miles) + ' MIL')
        if cientos:
            partes.append(menor_mil(cientos))
        texto = ' '.join(partes)
    de = ' DE' if enteros and enteros % 1000000 == 0 else ''
    return texto + de + ' PESOS ' + str(centavos).zfill(2) + '/100 M.N.'

@app.route('/api/requisicion/<rid>/rfq', methods=['POST'])
def crear_solicitud_a_proveedor(rid):
    """Compras arma una solicitud de cotizacion para un proveedor con los articulos que elige."""
    d = request.json or {}
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    proveedor = (d.get('proveedor') or '').strip()
    contacto = (d.get('contacto') or '').strip()
    if not proveedor:
        return jsonify({'ok': False, 'error': 'Escribe el proveedor'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede pedir cotizaciones'}), 403
    items = o.get('items') or []
    indices = sorted({int(i) for i in (d.get('indices') or []) if str(i).lstrip('-').isdigit()})
    indices = [i for i in indices if 0 <= i < len(items) and isinstance(items[i], dict)
               and (items[i].get('cantidad') or items[i].get('descripcion'))]
    if not indices:
        return jsonify({'ok': False, 'error': 'Elige al menos un artículo'}), 400
    if not isinstance(o.get('rfqs'), list):
        o['rfqs'] = []
    folio = 'SC-' + str(o.get('folio') or 0).zfill(4) + '-' + str(len(o['rfqs']) + 1)
    o['rfqs'].append({'folio': folio, 'proveedor': proveedor, 'contacto': contacto, 'indices': indices,
                      'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M'), 'elaboro_email': firmante_email})
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    return jsonify({'ok': True, 'folio': folio, 'indice': len(o['rfqs']) - 1})

@app.route('/api/requisicion/<rid>/rfq/<int:idx>/pdf')
def solicitud_a_proveedor_pdf(rid, idx):
    """PDF 'Solicitud de cotizacion' para un proveedor: mismo encabezado que la PO, sin precios."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.pdfgen import canvas as pdfcanvas
    from reportlab.lib.utils import simpleSplit

    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    rfqs = o.get('rfqs') or []
    if idx < 0 or idx >= len(rfqs):
        return jsonify({'error': 'No encontrada'}), 404
    sc = rfqs[idx]
    items = o.get('items') or []
    partidas = [items[i] for i in sc.get('indices', []) if 0 <= i < len(items) and isinstance(items[i], dict)]

    buf = io.BytesIO()
    W, H = letter
    c = pdfcanvas.Canvas(buf, pagesize=letter)
    c.setTitle('Solicitud de cotización ' + sc['folio'])
    AZUL = colors.HexColor('#1f3864')
    NEGRO = colors.black
    GRIS = colors.HexColor('#999999')
    m = 0.75*cm
    x0, x1 = m, W - m
    y_top = H - m

    def t(s, x, y, size=7, bold=False, color=NEGRO, align='left'):
        c.setFont('Helvetica-Bold' if bold else 'Helvetica', size)
        c.setFillColor(color)
        s = str(s if s is not None else '')
        if align == 'right':
            c.drawRightString(x, y, s)
        elif align == 'center':
            c.drawCentredString(x, y, s)
        else:
            c.drawString(x, y, s)

    c.setStrokeColor(NEGRO); c.setLineWidth(0.8)
    c.rect(x0, m, x1 - x0, y_top - m)

    # Emisor (igual que la PO)
    lx = x0 + 0.4*cm
    y = y_top - 0.75*cm
    t(PO_EMISOR['nombre'], lx, y, 11, True, AZUL)
    y -= 0.42*cm
    t('R.F.C.: ' + PO_EMISOR['rfc'], lx, y, 8, True)
    for linea in simpleSplit(PO_EMISOR['direccion'], 'Helvetica', 7, 10.5*cm):
        y -= 0.33*cm
        t(linea, lx, y, 7)

    # Proveedor
    y -= 1.3*cm
    t('PROVEEDOR', lx, y, 7, True, GRIS)
    y -= 0.42*cm
    for linea in simpleSplit(sc.get('proveedor', ''), 'Helvetica-Bold', 9, 10.5*cm):
        t(linea, lx, y, 9, True, AZUL)
        y -= 0.38*cm
    if sc.get('contacto'):
        t('Contacto: ' + sc['contacto'], lx, y, 7.5)
        y -= 0.33*cm
    y_fin_encabezado = y - 0.4*cm

    # Titulo, logo y folio
    rx0, rx1 = x1 - 8.4*cm, x1 - 0.3*cm
    rcx = (rx0 + rx1) / 2
    t('SOLICITUD DE COTIZACIÓN', rcx, y_top - 0.8*cm, 12, True, AZUL, 'center')
    logo = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'adpack-icon-web.png')
    if os.path.exists(logo):
        c.drawImage(logo, rcx - 1.25*cm, y_top - 3.25*cm, width=2.5*cm, height=2.2*cm,
                    preserveAspectRatio=True, mask='auto')
    by = y_top - 5.0*cm
    c.rect(rx0, by, rx1 - rx0, 1.7*cm)
    c.line(rx0, by + 1.0*cm, rx1, by + 1.0*cm)
    t('Fecha: ' + (sc.get('fecha') or '')[:10], rcx, by + 1.25*cm, 8, True, AZUL, 'center')
    t('Folio: ' + sc['folio'], rcx, by + 0.38*cm, 10.5, True, AZUL, 'center')

    # Tabla de articulos: el proveedor llena precio y tiempo de entrega
    ty = min(y_fin_encabezado, by - 0.5*cm)
    c.setLineWidth(1)
    c.line(x0, ty, x1, ty)
    cols = {'n': x0 + 0.5*cm, 'cant': x0 + 1.6*cm, 'um': x0 + 3.0*cm, 'desc': x0 + 4.0*cm,
            'pu': x0 + 14.2*cm, 'te': x0 + 17.1*cm}
    hy = ty - 0.45*cm
    t('#', cols['n'], hy, 6.5, True, NEGRO, 'center')
    t('CANTIDAD', cols['cant'], hy, 6.5, True, NEGRO, 'center')
    t('UNIDAD', cols['um'], hy, 6.5, True, NEGRO, 'center')
    t('DESCRIPCIÓN', cols['desc'], hy, 6.5, True)
    t('PRECIO UNITARIO', cols['pu'] + 1.3*cm, hy, 6.5, True, NEGRO, 'center')
    t('TIEMPO DE ENTREGA', cols['te'] + 1.4*cm, hy, 6.5, True, NEGRO, 'center')
    c.setLineWidth(0.8)
    c.line(x0, ty - 0.7*cm, x1, ty - 0.7*cm)
    py = ty - 1.25*cm
    desc_w = cols['pu'] - cols['desc'] - 0.4*cm
    c.setStrokeColor(colors.HexColor('#bbbbbb')); c.setLineWidth(0.5)
    for n, it in enumerate(partidas, start=1):
        lineas = simpleSplit(str(it.get('descripcion') or ''), 'Helvetica', 7.5, desc_w) or ['']
        t(n, cols['n'], py, 7.5, False, NEGRO, 'center')
        t(it.get('cantidad') or '', cols['cant'], py, 7.5, False, NEGRO, 'center')
        t(it.get('unidad') or '', cols['um'], py, 7.5, False, NEGRO, 'center')
        for i, linea in enumerate(lineas):
            t(linea, cols['desc'], py - i*0.32*cm, 7.5)
        c.line(cols['pu'], py - 0.08*cm, cols['pu'] + 2.6*cm, py - 0.08*cm)
        c.line(cols['te'], py - 0.08*cm, cols['te'] + 2.8*cm, py - 0.08*cm)
        py -= max(1, len(lineas)) * 0.32*cm + 0.35*cm
    c.setStrokeColor(NEGRO)

    # Alcance y nota
    ay = min(py - 0.4*cm, 6.5*cm)
    if o.get('alcance'):
        t('ALCANCE / ESPECIFICACIONES', lx, ay, 7, True)
        for i, linea in enumerate(simpleSplit(o['alcance'], 'Helvetica', 7.5, x1 - x0 - 1*cm)[:8]):
            t(linea, lx, ay - 0.36*cm - i*0.32*cm, 7.5)
    compras = email_compras_de(o)
    t('Favor de enviar su cotización indicando precio unitario, tiempo de entrega y vigencia'
      + (' a ' + compras if compras else '') + '.', lx, 2.2*cm, 8, True)
    t('Referencia interna: ' + folio_prefijo(o) + str(o.get('folio') or 0).zfill(4), lx, 1.7*cm, 7, False, GRIS)
    t('Este documento no es una orden de compra', W/2, m + 0.45*cm, 7.5, True, NEGRO, 'center')

    c.save(); buf.seek(0)
    nombre_prov = re.sub(r'[^A-Za-z0-9]+', '_', sc.get('proveedor') or '').strip('_')[:40]
    return send_file(buf, mimetype='application/pdf',
                     download_name='Solicitud de cotizacion ' + sc['folio'] + (' ' + nombre_prov if nombre_prov else '') + '.pdf',
                     as_attachment=False)

@app.route('/api/requisicion/<rid>/po/<int:idx>/pdf')
def requisicion_po_pdf(rid, idx):
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.pdfgen import canvas as pdfcanvas
    from reportlab.lib.utils import simpleSplit

    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    pos = o.get('pos') or []
    if idx < 0 or idx >= len(pos) or not pos[idx].get('generada'):
        return jsonify({'error': 'Esta PO no fue generada en el sistema'}), 404
    po = pos[idx]

    buf = io.BytesIO()
    W, H = letter
    c = pdfcanvas.Canvas(buf, pagesize=letter)
    c.setTitle('Orden de Compra ' + po['numero'])
    AZUL = colors.HexColor('#1f3864')
    NEGRO = colors.black
    m = 0.75*cm
    x0, x1 = m, W - m
    y_top = H - m

    def t(s, x, y, size=7, bold=False, color=NEGRO, align='left'):
        c.setFont('Helvetica-Bold' if bold else 'Helvetica', size)
        c.setFillColor(color)
        s = str(s if s is not None else '')
        if align == 'right':
            c.drawRightString(x, y, s)
        elif align == 'center':
            c.drawCentredString(x, y, s)
        else:
            c.drawString(x, y, s)

    def dinero(v):
        return '${:,.2f}'.format(v)

    # Marco general
    c.setStrokeColor(NEGRO); c.setLineWidth(0.8)
    c.rect(x0, m, x1 - x0, y_top - m)

    # Emisor
    lx = x0 + 0.4*cm
    y = y_top - 0.75*cm
    t(PO_EMISOR['nombre'], lx, y, 11, True, AZUL)
    y -= 0.42*cm
    t('R.F.C.: ' + PO_EMISOR['rfc'], lx, y, 8, True)
    for linea in simpleSplit(PO_EMISOR['direccion'], 'Helvetica', 7, 10.5*cm):
        y -= 0.33*cm
        t(linea, lx, y, 7)
    y -= 1.0*cm
    t(PO_EMISOR['regimen'], lx, y, 7)
    y -= 0.33*cm
    t('NÚMERO DE SERIE DEL CERTIFICADO DE SELLO DIGITAL DEL EMISOR:', lx, y, 7)
    y -= 0.33*cm
    t('NÚMERO DE SERIE DEL CERTIFICADO DE SELLO DIGITAL DEL SAT:', lx, y, 7)

    # Proveedor
    y -= 1.2*cm
    y_prov = y
    for i, linea in enumerate(simpleSplit(po.get('proveedor_nombre', ''), 'Helvetica-Bold', 8.5, 10.5*cm)):
        t(linea, lx, y - i*0.36*cm, 8.5, True, AZUL)
        y_prov = y - i*0.36*cm
    y = y_prov - 0.38*cm
    t('R.F.C.: ' + (po.get('proveedor_rfc') or ''), lx, y, 8, True)
    y -= 1.35*cm
    t('MÉTODO DE PAGO: ' + po.get('metodo_pago', ''), lx, y, 7)
    y -= 0.33*cm
    t('FORMA DE PAGO: ' + po.get('forma_pago', ''), lx, y, 7)
    y_fin_encabezado = y - 0.55*cm

    # Titulo, logo y folio
    rx0, rx1 = x1 - 8.4*cm, x1 - 0.3*cm
    rcx = (rx0 + rx1) / 2
    t('ORDEN DE COMPRA', rcx, y_top - 0.8*cm, 12, True, AZUL, 'center')
    logo = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'adpack-icon-web.png')
    if os.path.exists(logo):
        c.drawImage(logo, rcx - 1.25*cm, y_top - 3.25*cm, width=2.5*cm, height=2.2*cm,
                    preserveAspectRatio=True, mask='auto')
    by = y_top - 5.0*cm
    c.setLineWidth(0.8)
    c.rect(rx0, by, rx1 - rx0, 1.7*cm)
    c.line(rx0, by + 1.0*cm, rx1, by + 1.0*cm)
    t('Comprobante Tradicional', rcx, by + 1.25*cm, 8, True, AZUL, 'center')
    t('Folio Interno: ' + po['numero'], rcx, by + 0.38*cm, 10.5, True, AZUL, 'center')

    ry = by - 0.85*cm
    datos = [('MONEDA:', po.get('moneda', '')),
             ('TIPO DE CAMBIO:', '{:.5f}'.format(po.get('tipo_cambio') or 0)),
             ('FECHA ELABORACIÓN:', po.get('fecha_elaboracion', '')),
             ('FECHA VENCIMIENTO:', po.get('fecha_vencimiento') or po.get('fecha_elaboracion', ''))]
    for et, val in datos:
        t(et, rx0 + 0.05*cm, ry, 7, True)
        t(val, rx1, ry, 7, et == 'MONEDA:', NEGRO, 'right')
        ry -= 0.33*cm

    # Tabla de partidas
    ty = min(y_fin_encabezado, ry - 0.2*cm)
    c.setLineWidth(1)
    c.line(x0, ty, x1, ty)
    # Posiciones tomadas del formato original (cm desde el borde izquierdo del marco)
    cols = {'cant': x0 + 0.85*cm, 'um': x0 + 2.2*cm, 'cod': x0 + 3.95*cm, 'desc': x0 + 5.05*cm,
            'pu_h': x0 + 14.9*cm, 'pu': x0 + 15.45*cm, 'imp_h': x0 + 16.7*cm, 'imp_t': x0 + 15.8*cm,
            'imp_v': x0 + 17.65*cm, 'importe_h': x0 + 18.6*cm, 'importe': x0 + 19.15*cm}
    hy = ty - 0.4*cm
    t('CANTIDAD', cols['cant'], hy, 6.5, True, NEGRO, 'center')
    t('UNIDAD', cols['um'], hy, 6.5, True, NEGRO, 'center')
    t('DE MEDIDA', cols['um'], hy - 0.3*cm, 6.5, True, NEGRO, 'center')
    t('NÚMERO', cols['cod'], hy, 6.5, True, NEGRO, 'center')
    t('IDENTIFICACIÓN', cols['cod'], hy - 0.3*cm, 6.5, True, NEGRO, 'center')
    t('DESCRIPCIÓN / CONCEPTO', cols['desc'], hy, 6.5, True)
    t('VALOR', cols['pu_h'], hy, 6.5, True, NEGRO, 'center')
    t('UNITARIO', cols['pu_h'], hy - 0.3*cm, 6.5, True, NEGRO, 'center')
    t('IMPUESTO', cols['imp_h'], hy, 6.5, True, NEGRO, 'center')
    t('IMPORTE', cols['importe_h'], hy, 6.5, True, NEGRO, 'center')
    c.setLineWidth(0.8)
    c.line(x0, ty - 0.95*cm, x1, ty - 0.95*cm)

    iva_pct = po.get('iva_pct', 16) or 0
    subtotal = iva_total = 0.0
    py = ty - 1.55*cm
    desc_w = cols['pu_h'] - cols['desc'] - 1.1*cm
    for p in po.get('partidas', []):
        importe = round(p['cantidad'] * p['precio'], 2)
        iva = round(importe * iva_pct / 100, 2)
        subtotal += importe
        iva_total += iva
        lineas = simpleSplit(p.get('descripcion', ''), 'Helvetica', 7, desc_w) or ['']
        t('{:,.2f}'.format(p['cantidad']), cols['cant'], py, 7, False, NEGRO, 'center')
        t(p.get('unidad', ''), cols['um'], py, 7, False, NEGRO, 'center')
        t(p.get('codigo', ''), cols['cod'], py, 7, False, NEGRO, 'center')
        for i, linea in enumerate(lineas):
            t(linea, cols['desc'], py - i*0.3*cm, 7)
        t(dinero(p['precio']), cols['pu'], py, 7, False, NEGRO, 'right')
        t('002-IVA' if iva_pct else '', cols['imp_t'], py, 7)
        t(dinero(iva), cols['imp_v'], py, 7, False, NEGRO, 'right')
        t(dinero(importe), cols['importe'], py, 7, False, NEGRO, 'right')
        py -= max(1, len(lineas)) * 0.3*cm + 0.25*cm
    total = round(subtotal + iva_total, 2)

    # Totales
    ty2 = 8.3*cm
    etx, vx = x0 + 16.3*cm, cols['importe']
    t('SUBTOTAL:', etx, ty2, 7.5, True, NEGRO, 'right'); t('{:,.2f}'.format(subtotal), vx, ty2, 7.5, False, NEGRO, 'right')
    t('IVA:', etx, ty2 - 0.33*cm, 7.5, True, NEGRO, 'right'); t(dinero(iva_total), vx, ty2 - 0.33*cm, 7.5, False, NEGRO, 'right')
    t('TOTAL IMPUESTOS RETENIDOS:', etx, ty2 - 0.66*cm, 7.5, True, NEGRO, 'right'); t('0.00', vx, ty2 - 0.66*cm, 7.5, False, NEGRO, 'right')
    c.setLineWidth(0.6); c.line(etx + 0.1*cm, ty2 - 0.75*cm, vx, ty2 - 0.75*cm)
    t('TOTAL:', etx, ty2 - 1.0*cm, 8, True, NEGRO, 'right'); t(dinero(total), vx, ty2 - 1.0*cm, 8, True, NEGRO, 'right')
    t('CANTIDAD CON LETRA', lx, ty2 - 1.2*cm, 7.5, True)
    t('***( ' + numero_a_letras(total) + ')***', lx + 3.2*cm, ty2 - 1.2*cm, 7.5, True)

    # Observaciones y referencia
    oy = 3.2*cm
    bw = (x1 - x0 - 1.4*cm) / 2
    for i, (titulo, texto) in enumerate([('OBSERVACIONES DEL DOCUMENTO', po.get('observaciones', '')),
                                         ('REFERENCIA DEL DOCUMENTO', po.get('referencia', ''))]):
        bx = lx + i*(bw + 0.6*cm)
        t(titulo, bx, oy + 1.4*cm, 6.5, True)
        c.setLineWidth(0.8); c.rect(bx, oy, bw, 1.2*cm)
        for j, linea in enumerate(simpleSplit(texto or '', 'Helvetica', 7, bw - 0.3*cm)[:3]):
            t(linea, bx + 0.15*cm, oy + 0.85*cm - j*0.3*cm, 7)

    t('1/1', lx, m + 0.45*cm, 7, False, AZUL)
    t('Este documento No es un Comprobante Fiscal Digital', W/2, m + 0.45*cm, 7.5, True, NEGRO, 'center')

    c.save(); buf.seek(0)
    prov = re.sub(r'[^A-Za-z0-9]', '', po.get('proveedor_rfc') or '')
    return send_file(buf, mimetype='application/pdf',
                     download_name='PO Proveedor ' + po['numero'] + (' ' + prov if prov else '') + '.pdf',
                     as_attachment=False)

# ── Adjuntos de requisiciones (PDF / Excel) en Supabase Storage ──
ADJ_BUCKET = 'requisiciones'
ADJ_EXT = {'.pdf': 'application/pdf',
           '.xls': 'application/vnd.ms-excel',
           '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
           '.xml': 'application/xml'}
ADJ_MAX_MB = 15

def archivos_validos(lista):
    """Archivos ya subidos con /api/requisicion/adjunto que se ligan a una cotizacion o factura."""
    limpios = []
    for a in (lista if isinstance(lista, list) else []):
        if isinstance(a, dict) and isinstance(a.get('ruta'), str) and a['ruta'] and '..' not in a['ruta']:
            limpios.append({'nombre': str(a.get('nombre') or a['ruta'].split('/')[-1])[:200], 'ruta': a['ruta'],
                            'tamano': int(a.get('tamano') or 0)})
    return limpios

def _storage_headers(content_type=None):
    h = {'apikey': SB_KEY, 'Authorization': f'Bearer {SB_KEY}'}
    if content_type:
        h['Content-Type'] = content_type
    return h

def _asegurar_bucket():
    r = requests.get(SB_URL + '/storage/v1/bucket/' + ADJ_BUCKET, headers=_storage_headers(), timeout=15)
    if r.status_code == 200:
        return
    requests.post(SB_URL + '/storage/v1/bucket', headers=_storage_headers('application/json'),
                  json={'id': ADJ_BUCKET, 'name': ADJ_BUCKET, 'public': False}, timeout=15)

@app.route('/api/adjuntos/estado', methods=['GET'])
def api_adjuntos_estado():
    # Diagnostico de solo lectura: confirma que Supabase Storage responde
    try:
        r = requests.get(SB_URL + '/storage/v1/bucket', headers=_storage_headers(), timeout=15)
        return jsonify({'ok': r.status_code == 200, 'status': r.status_code})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)})

@app.route('/api/requisicion/adjunto', methods=['POST'])
def subir_adjunto_requisicion():
    f = request.files.get('archivo')
    if not f or not f.filename:
        return jsonify({'ok': False, 'error': 'No se recibió el archivo'}), 400
    nombre = os.path.basename(f.filename)
    ext = os.path.splitext(nombre)[1].lower()
    if ext not in ADJ_EXT:
        return jsonify({'ok': False, 'error': 'Solo se permiten archivos PDF, Excel o XML (.pdf, .xls, .xlsx, .xml)'}), 400
    datos = f.read()
    if len(datos) > ADJ_MAX_MB * 1024 * 1024:
        return jsonify({'ok': False, 'error': 'El archivo pasa de ' + str(ADJ_MAX_MB) + ' MB'}), 400
    seguro = re.sub(r'[^A-Za-z0-9._-]', '_', nombre)
    ruta = datetime.datetime.now().strftime('%Y%m') + '/' + hashlib.sha1(os.urandom(16)).hexdigest()[:12] + '_' + seguro
    try:
        _asegurar_bucket()
        r = requests.post(SB_URL + '/storage/v1/object/' + ADJ_BUCKET + '/' + ruta,
                          headers=_storage_headers(ADJ_EXT[ext]), data=datos, timeout=60)
        if r.status_code not in (200, 201):
            return jsonify({'ok': False, 'error': 'No se pudo guardar el archivo (' + str(r.status_code) + ')'}), 502
    except Exception as e:
        return jsonify({'ok': False, 'error': 'No se pudo guardar el archivo: ' + str(e)}), 502
    return jsonify({'ok': True, 'adjunto': {'nombre': nombre, 'ruta': ruta, 'tamano': len(datos),
                                            'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M')}})

ADJ_IMG = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png'}

@app.route('/api/requisicion/imagen', methods=['POST'])
def subir_imagen_requisicion():
    # Dibujos o imagenes del Alcance de Trabajo (A6.I3.F7)
    f = request.files.get('archivo')
    if not f or not f.filename:
        return jsonify({'ok': False, 'error': 'No se recibió la imagen'}), 400
    nombre = os.path.basename(f.filename)
    ext = os.path.splitext(nombre)[1].lower()
    if ext not in ADJ_IMG:
        return jsonify({'ok': False, 'error': 'Solo se permiten imágenes JPG o PNG'}), 400
    datos = f.read()
    if len(datos) > 8 * 1024 * 1024:
        return jsonify({'ok': False, 'error': 'La imagen pasa de 8 MB'}), 400
    seguro = re.sub(r'[^A-Za-z0-9._-]', '_', nombre)
    ruta = 'alcance/' + datetime.datetime.now().strftime('%Y%m') + '/' + hashlib.sha1(os.urandom(16)).hexdigest()[:12] + '_' + seguro
    try:
        _asegurar_bucket()
        r = requests.post(SB_URL + '/storage/v1/object/' + ADJ_BUCKET + '/' + ruta,
                          headers=_storage_headers(ADJ_IMG[ext]), data=datos, timeout=60)
        if r.status_code not in (200, 201):
            return jsonify({'ok': False, 'error': 'No se pudo guardar la imagen (' + str(r.status_code) + ')'}), 502
    except Exception as e:
        return jsonify({'ok': False, 'error': 'No se pudo guardar la imagen: ' + str(e)}), 502
    return jsonify({'ok': True, 'adjunto': {'nombre': nombre, 'ruta': ruta, 'tamano': len(datos)}})

@app.route('/api/requisicion/adjunto/<path:ruta>', methods=['GET'])
def descargar_adjunto_requisicion(ruta):
    if '..' in ruta:
        return jsonify({'error': 'Ruta inválida'}), 400
    r = requests.get(SB_URL + '/storage/v1/object/' + ADJ_BUCKET + '/' + ruta, headers=_storage_headers(), timeout=60)
    if r.status_code != 200:
        return jsonify({'error': 'Archivo no encontrado'}), 404
    ext = os.path.splitext(ruta)[1].lower()
    nombre = ruta.split('/')[-1].split('_', 1)[-1]
    mime = ADJ_EXT.get(ext) or ADJ_IMG.get(ext) or 'application/octet-stream'
    return send_file(io.BytesIO(r.content), mimetype=mime,
                     download_name=nombre, as_attachment=(ext != '.pdf' and ext not in ADJ_IMG))

@app.route('/api/requisicion/<rid>/cotizacion', methods=['POST'])
def registrar_cotizacion_requisicion(rid):
    d = request.json or {}
    cot_numero = (d.get('cotizacion_numero') or '').strip()
    cot_proveedor = (d.get('proveedor') or '').strip()
    cot_link = normalizar_link(d.get('cotizacion_link'))
    cot_archivos = archivos_validos(d.get('archivos'))
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    if not cot_numero and not cot_link and not cot_archivos:
        return jsonify({'ok': False, 'error': 'Escribe el No. de cotización, pega el link o adjunta el archivo'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede registrar la cotización'}), 403
    if not isinstance(o.get('cotizaciones'), list):
        o['cotizaciones'] = []
    o['cotizaciones'].append({'numero': cot_numero, 'proveedor': cot_proveedor, 'link': cot_link, 'archivos': cot_archivos,
                              'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M')})
    # Solicitud de cotizacion: Compras no firma; al registrar la primera cotizacion queda atendida
    atendida_ahora = False
    if o.get('tipo_doc') == 'cotizacion':
        if not isinstance(o.get('firmas'), dict):
            o['firmas'] = {}
        apr = o['firmas'].get('aprobo')
        if not (isinstance(apr, dict) and apr.get('estado') == 'aprobado'):
            fecha = ahora_mx().strftime('%d/%m/%Y %H:%M')
            nombre = firmante_email
            try:
                u = sb.select('users', select='nombre', email='eq.' + firmante_email) if firmante_email else []
                nombre = (u[0].get('nombre') or firmante_email) if u else firmante_email
            except Exception:
                pass
            o['firmas']['aprobo'] = {'nombre': nombre or 'Compras', 'email': firmante_email, 'fecha': fecha,
                                     'serie': 'N/A', 'estado': 'aprobado', 'automatica': True,
                                     'comentario': 'Cotización registrada por Compras'}
            o['firmas']['presidenta'] = {'nombre': 'No requerida', 'email': '', 'estado': 'aprobado',
                                         'no_requerida': True, 'fecha': fecha, 'serie': 'N/A',
                                         'comentario': 'Solicitud de cotización atendida por Compras'}
            atendida_ahora = True
    avisar = _cotizacion_marcar_aviso(o)
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    if avisar:
        _cotizacion_avisar_solicitante(o, rid)
    return jsonify({'ok': True})

def _cotizacion_marcar_aviso(o):
    """True si hay que avisar al solicitante: Compras ya la hizo visible, tiene cotizaciones y no se ha avisado."""
    if o.get('tipo_doc') != 'cotizacion' or o.get('aviso_cot_enviado') or not o.get('cot_visible'):
        return False
    if not (o.get('solicitante_email') or '').strip():
        return False
    if not (o.get('cotizaciones') or []):
        return False
    o['aviso_cot_enviado'] = True
    return True

def _cotizacion_avisar_solicitante(o, rid):
    folio_txt = folio_prefijo(o) + str(o.get('folio') or 0).zfill(4)
    link = BASE_URL_PUBLICO + '/?req=' + rid
    cuerpo = ('<p>Hola ' + html_escape(o.get('solicitante') or '') + ',</p>'
              '<p>Compras ya registró cotización para tu solicitud <b>' + folio_txt + '</b>.</p>'
              + _tabla_items_html(o) +
              '<p>Revísala en el sistema; si se va a comprar, presiona Pasar a compra: '
              '<a href="' + link + '">' + link + '</a></p>')
    try:
        enviar_correo(o['solicitante_email'].strip(), 'Cotización lista ' + folio_txt, cuerpo)
    except Exception:
        pass

@app.route('/api/requisicion/<rid>/cotizacion-autorizar', methods=['POST'])
def cotizacion_autorizar(rid):
    """Compras autoriza (o no) la solicitud de cotizacion ya cotizada. Sin autorizacion el usuario
    no puede pasarla a requisicion; si no la autoriza debe dejar comentario."""
    d = request.json or {}
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    estado = d.get('estado')
    comentario = (d.get('comentario') or '').strip()
    if estado not in ('autorizada', 'no_autorizada'):
        return jsonify({'ok': False, 'error': 'Datos inválidos'}), 400
    if estado == 'no_autorizada' and not comentario:
        return jsonify({'ok': False, 'error': 'Escribe un comentario de por qué no se autoriza'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    if o.get('tipo_doc') != 'cotizacion':
        return jsonify({'ok': False, 'error': 'Solo aplica a solicitudes de cotización'}), 400
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede autorizar'}), 403
    if not (o.get('cotizaciones') or []):
        return jsonify({'ok': False, 'error': 'Primero registra al menos una cotización'}), 400
    nombre = firmante_email
    try:
        u = sb.select('users', select='nombre', email='eq.' + firmante_email) if firmante_email else []
        nombre = (u[0].get('nombre') or firmante_email) if u else firmante_email
    except Exception:
        pass
    o['autorizacion_cot'] = {'estado': estado, 'comentario': comentario, 'nombre': nombre,
                             'email': firmante_email, 'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M')}
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    destinatario = (o.get('solicitante_email') or '').strip()
    if destinatario:
        folio_txt = folio_prefijo(o) + str(o.get('folio') or 0).zfill(4)
        link = BASE_URL_PUBLICO + '/?req=' + rid
        if estado == 'autorizada':
            txt_estado = '<p>Compras <b>autorizó</b> tu solicitud <b>' + folio_txt + '</b>. Ya puedes pasarla a requisición.</p>'
        else:
            txt_estado = '<p>Compras <b>no autorizó</b> tu solicitud <b>' + folio_txt + '</b>.</p>'
        cuerpo = ('<p>Hola ' + html_escape(o.get('solicitante') or '') + ',</p>' + txt_estado
                  + ('<p><b>Comentario:</b> ' + html_escape(comentario) + '</p>' if comentario else '')
                  + '<p><a href="' + link + '">' + link + '</a></p>')
        try:
            enviar_correo(destinatario, ('Autorizada ' if estado == 'autorizada' else 'No autorizada ') + folio_txt, cuerpo)
        except Exception:
            pass
    return jsonify({'ok': True})

@app.route('/api/requisicion/<rid>/cotizaciones-visible', methods=['POST'])
def cotizaciones_visible(rid):
    """Compras decide con un checkbox en la solicitud si el usuario ve las cotizaciones."""
    d = request.json or {}
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede cambiar la visibilidad'}), 403
    o['cot_visible'] = bool(d.get('visible'))
    avisar = _cotizacion_marcar_aviso(o)
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    if avisar:
        _cotizacion_avisar_solicitante(o, rid)
    return jsonify({'ok': True})

# Tope de la caja chica: compras menores a esto se pagan sin PO ni cotizacion
CAJA_CHICA_MAX = 2000

@app.route('/api/requisicion/<rid>/caja-chica', methods=['POST'])
def registrar_caja_chica_requisicion(rid):
    """Compra pagada con caja chica: en lugar de PO + factura se registra el monto y el ticket.
    Queda como una PO 'CAJA CHICA' con su comprobante, asi la requisicion se cierra igual."""
    d = request.json or {}
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    monto = _num(d.get('monto'))
    proveedor = (d.get('proveedor') or '').strip()
    archivos = archivos_validos(d.get('archivos'))
    if monto <= 0:
        return jsonify({'ok': False, 'error': 'Escribe el monto pagado'}), 400
    if monto >= CAJA_CHICA_MAX:
        return jsonify({'ok': False, 'error': 'La caja chica es solo para compras menores a $2,000; esta compra necesita PO'}), 400
    if not archivos:
        return jsonify({'ok': False, 'error': 'Adjunta el ticket o la nota de la compra'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede registrar la compra'}), 403
    if o.get('tipo_doc') == 'cotizacion':
        return jsonify({'ok': False, 'error': 'Una solicitud de cotización no se compra: conviértela en requisición de compra'}), 400
    if not (isinstance(o.get('firmas'), dict) and isinstance(o['firmas'].get('presidenta'), dict) and o['firmas']['presidenta'].get('estado') == 'aprobado'):
        return jsonify({'ok': False, 'error': 'La requisición todavía no está aprobada'}), 400
    if not isinstance(o.get('pos'), list):
        o['pos'] = []
    if not isinstance(o.get('facturas'), list):
        o['facturas'] = []
    if any(not p.get('caja_chica') for p in o['pos']):
        return jsonify({'ok': False, 'error': 'Esta requisición ya tiene orden de compra: no se puede registrar como caja chica'}), 400
    previas = sum(1 for p in o['pos'] if p.get('caja_chica'))
    numero = 'CAJA CHICA' + ('' if previas == 0 else ' ' + str(previas + 1))
    fecha = ahora_mx().strftime('%d/%m/%Y %H:%M')
    gasto_email = (d.get('gasto_por_email') or '').strip().lower()
    if not gasto_email:
        return jsonify({'ok': False, 'error': 'Indica quién hizo el gasto (para el reembolso)'}), 400
    u = sb.select('users', select='nombre', email='eq.' + gasto_email)
    gasto_nombre = (u[0].get('nombre') if u else '') or gasto_email
    o['pos'].append({'numero': numero, 'caja_chica': True, 'monto': monto, 'proveedor_nombre': proveedor,
                     'fecha': fecha, 'creado': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ'),
                     'archivos': archivos, 'elaboro_email': firmante_email,
                     'gasto_por': {'email': gasto_email, 'nombre': gasto_nombre}, 'reembolso': None})
    o['facturas'].append({'numero': 'Ticket caja chica', 'po_numero': numero, 'link': '', 'archivos': archivos,
                          'fecha': fecha})
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    avisar_compra_al_solicitante(o, rid, numero, caja_chica=True)
    return jsonify({'ok': True, 'numero': numero})

@app.route('/api/requisicion/<rid>/caja-chica/reembolso', methods=['POST'])
def reembolsar_caja_chica(rid):
    """Compras registra que ya se le devolvio el dinero a quien hizo el gasto de caja chica."""
    d = request.json or {}
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    numero = (d.get('numero') or '').strip()
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede registrar el reembolso'}), 403
    p = next((p for p in (o.get('pos') or []) if p.get('caja_chica') and p.get('numero') == numero), None)
    if not p:
        return jsonify({'ok': False, 'error': 'No se encontró esa compra por caja chica'}), 404
    if not p.get('reembolso'):
        u = sb.select('users', select='nombre', email='eq.' + firmante_email) if firmante_email else []
        p['reembolso'] = {'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M'), 'email': firmante_email,
                          'nombre': (u[0].get('nombre') if u else '') or firmante_email}
        sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    return jsonify({'ok': True})

@app.route('/api/requisicion/<rid>/fecha-compromiso', methods=['POST'])
def fecha_compromiso_requisicion(rid):
    """Compras indica para cuando se compromete a entregar el material; se avisa al solicitante."""
    d = request.json or {}
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    fecha = (d.get('fecha') or '').strip()
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', fecha):
        return jsonify({'ok': False, 'error': 'Elige la fecha compromiso de entrega'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede poner la fecha compromiso'}), 403
    if o.get('tipo_doc') == 'cotizacion':
        return jsonify({'ok': False, 'error': 'La solicitud de cotización no lleva fecha compromiso de entrega'}), 400
    if not any(not p.get('caja_chica') for p in (o.get('pos') or [])):
        return jsonify({'ok': False, 'error': 'Primero genera la PO; la fecha compromiso se pone después'}), 400
    anterior = o.get('fecha_compromiso')
    o['fecha_compromiso'] = fecha
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    if fecha != anterior and o.get('solicitante_email'):
        folio_txt = folio_prefijo(o) + str(o.get('folio') or 0).zfill(4)
        link = BASE_URL_PUBLICO + '/?req=' + str(rid)
        legible = '/'.join(reversed(fecha.split('-')))
        cuerpo = ('<p>Hola ' + html_escape(o.get('solicitante') or '') + ',</p>'
                  '<p>Compras ' + ('cambió' if anterior else 'puso') + ' la <b>fecha compromiso de entrega</b> de tu requisición <b>'
                  + folio_txt + '</b>: <b>' + legible + '</b>.</p>'
                  + _tabla_items_html(o) +
                  '<p>Ver en el sistema: <a href="' + link + '">' + link + '</a></p>')
        try:
            enviar_correo(o['solicitante_email'], 'Requisición ' + folio_txt + ' — entrega comprometida para ' + legible, cuerpo)
        except Exception:
            pass
    return jsonify({'ok': True})

@app.route('/api/requisicion/<rid>/recibido', methods=['POST'])
def marcar_recibido_requisicion(rid):
    """El solicitante confirma que recibio un articulo (indice dentro de items)."""
    d = request.json or {}
    email = (d.get('email') or '').strip().lower()
    try:
        idx = int(d.get('indice'))
    except (TypeError, ValueError):
        return jsonify({'ok': False, 'error': 'Artículo inválido'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    if not email or email != (o.get('solicitante_email') or '').strip().lower():
        return jsonify({'ok': False, 'error': 'Solo quien hizo la requisición puede marcar lo recibido'}), 403
    if not (o.get('pos') or o.get('po_numero')):
        return jsonify({'ok': False, 'error': 'Todavía no hay orden de compra'}), 400
    items = o.get('items') or []
    if idx < 0 or idx >= len(items) or not isinstance(items[idx], dict):
        return jsonify({'ok': False, 'error': 'Artículo inválido'}), 400
    if not items[idx].get('recibido'):
        nombre = ''
        u = sb.select('users', select='nombre', email='eq.' + email)
        if u:
            nombre = u[0].get('nombre') or ''
        items[idx]['recibido'] = {'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M'), 'email': email,
                                  'nombre': nombre or o.get('solicitante') or email}
        sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
        # Cuando ya se recibio todo, se avisa a Compras
        recibidos, total = estado_entrega(o)
        if total and recibidos >= total:
            avisar_recepcion_a_compras(o, rid)
    return jsonify({'ok': True})

@app.route('/api/requisicion/<rid>/factura', methods=['POST'])
def registrar_factura_requisicion(rid):
    d = request.json or {}
    factura_numero = (d.get('factura_numero') or '').strip()
    factura_link = normalizar_link(d.get('factura_link'))
    po_numero_liga = (d.get('po_numero') or '').strip()
    firmante_email = (d.get('firmante_email') or '').strip().lower()
    if not factura_numero:
        return jsonify({'ok': False, 'error': 'Falta el número de factura'}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    asignado = email_compras_de(o)
    if asignado and firmante_email != asignado:
        return jsonify({'ok': False, 'error': 'Solo Compras (' + asignado + ') puede registrar la factura'}), 403
    if not o.get('pos'):
        return jsonify({'ok': False, 'error': 'Primero hay que registrar al menos un No. de PO'}), 400
    if not isinstance(o.get('facturas'), list):
        o['facturas'] = []
    if len(o['facturas']) >= len(o['pos']):
        return jsonify({'ok': False, 'error': 'Ya se registraron todas las facturas necesarias (' + str(len(o['pos'])) + ')'}), 400
    o['facturas'].append({'numero': factura_numero, 'po_numero': po_numero_liga, 'link': factura_link,
                           'archivos': archivos_validos(d.get('archivos')),
                           'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M')})
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    return jsonify({'ok': True})

@app.route('/api/requisiciones/reporte/excel', methods=['GET'])
def reporte_requisiciones_excel():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    mes = (request.args.get('mes') or '').strip()       # 'YYYY-MM' o vacio = todos
    estado = (request.args.get('estado') or 'todas').strip()  # 'todas' | 'abiertas' | 'cerradas'
    email_aprobador_filtro = (request.args.get('email_aprobador') or '').strip().lower()

    rows = sb.select('requisiciones', select='data', order='folio.desc')
    reqs = [json.loads(r['data']) for r in rows]
    if email_aprobador_filtro:
        reqs = [o for o in reqs if (o.get('email_aprobador') or '').strip().lower() == email_aprobador_filtro]
    if mes:
        reqs = [o for o in reqs if (o.get('fecha') or '').startswith(mes)]
    def cerrada(o):
        n_pos = len(o.get('pos') or ([o['po_numero']] if o.get('po_numero') else []))
        n_fact = len(o.get('facturas') or ([o['factura_numero']] if o.get('factura_numero') else []))
        return n_pos > 0 and n_fact >= n_pos and not falta_entrega(o)
    if estado == 'abiertas':
        reqs = [o for o in reqs if not cerrada(o)]
    elif estado == 'cerradas':
        reqs = [o for o in reqs if cerrada(o)]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Requisiciones'
    headers = ['Folio', 'Fecha', 'Solicitante', 'Planta', 'Departamento', 'Tipo',
               'Estado', 'PO -> Factura', 'Justificación']
    GREEN = PatternFill('solid', fgColor='1A5C2A')
    for i, h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=i, value=h)
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = GREEN
        c.alignment = Alignment(horizontal='center')
    r_idx = 2
    for o in reqs:
        firmas = o.get('firmas') or {}
        rechazo_key = next((k for k in ('reviso', 'aprobo', 'presidenta')
                             if isinstance(firmas.get(k), dict) and firmas[k].get('estado') == 'rechazado'), None)
        pos = o.get('pos') or ([{'numero': o['po_numero']}] if o.get('po_numero') else [])
        facturas = o.get('facturas') or ([{'numero': o['factura_numero']}] if o.get('factura_numero') else [])
        if rechazo_key:
            estado_txt = 'Rechazada'
        elif pos and len(facturas) >= len(pos):
            ent = estado_entrega(o)
            estado_txt = ('Facturada - falta entrega (' + str(ent[0]) + '/' + str(ent[1]) + ' recibidos)') if falta_entrega(o) else 'Cerrada (entregada)'
        elif pos:
            estado_txt = 'Comprada - falta factura (' + str(len(facturas)) + '/' + str(len(pos)) + ')'
        elif isinstance(firmas.get('presidenta'), dict) and firmas['presidenta'].get('estado') == 'aprobado':
            estado_txt = 'Aprobada - falta compra'
        elif isinstance(firmas.get('aprobo'), dict) and firmas['aprobo'].get('estado') == 'aprobado':
            estado_txt = 'Pendiente Dirección'
        elif isinstance(firmas.get('reviso'), dict) and firmas['reviso'].get('estado') == 'aprobado':
            estado_txt = 'Pendiente Compras'
        else:
            estado_txt = 'Pendiente Revisión'
        ws.cell(row=r_idx, column=1, value=folio_prefijo(o) + str(o.get('folio') or 0).zfill(4))
        ws.cell(row=r_idx, column=2, value=o.get('fecha') or '')
        ws.cell(row=r_idx, column=3, value=o.get('solicitante') or '')
        ws.cell(row=r_idx, column=4, value=o.get('planta') or '')
        ws.cell(row=r_idx, column=5, value=o.get('departamento') or '')
        ws.cell(row=r_idx, column=6, value=o.get('tipo') or '')
        ws.cell(row=r_idx, column=7, value=estado_txt)
        pares = []
        for pi, p in enumerate(pos):
            factura_liga = next((f for f in facturas if f.get('po_numero') == p.get('numero')), None)
            if not factura_liga and pi < len(facturas):
                factura_liga = facturas[pi]
            pares.append(p.get('numero', '') + ' -> ' + (factura_liga.get('numero', '') if factura_liga else 'sin factura'))
        ws.cell(row=r_idx, column=8, value='; '.join(pares))
        ws.cell(row=r_idx, column=9, value=o.get('justificacion') or '')
        r_idx += 1
    for i in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(i)].width = 18

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    nombre = 'requisiciones_' + (mes or 'todas') + '_' + estado + '.xlsx'
    return send_file(buf, as_attachment=True, download_name=nombre,
                      mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.route('/api/requisicion/<rid>', methods=['DELETE'])
def borrar_requisicion(rid):
    sb.delete('requisiciones', return_rows=False, id='eq.' + rid)
    return jsonify({'ok': True})

def aprobadores_alternos():
    """{correo_principal: correo_alterno} configurado en Ajustes (clave 'aprobadores_alternos', JSON)."""
    try:
        rows = sb.select('ajustes', select='valor', clave='eq.aprobadores_alternos')
        mapa = json.loads(rows[0]['valor']) if rows and rows[0].get('valor') else {}
    except Exception:
        return {}
    return {str(k).strip().lower(): str(v).strip().lower() for k, v in mapa.items() if k and v}

@app.route('/api/requisicion/<rid>/firmar', methods=['POST'])
def firmar_requisicion(rid):
    d = request.json
    key = d.get('key')   # 'realizo', 'reviso', 'aprobo', 'presidenta'
    firma = d.get('firma')
    estado = d.get('estado', 'aprobado')   # 'aprobado' | 'rechazado'
    comentario = (d.get('comentario') or '').strip()
    if key not in ('realizo','reviso','aprobo','presidenta') or not firma or estado not in ('aprobado','rechazado'):
        return jsonify({'ok': False, 'error': 'Datos inválidos'}), 400
    if key != 'realizo' and not comentario:
        return jsonify({'ok': False, 'error': 'Escribe un comentario para ' + ('rechazar' if estado == 'rechazado' else 'aprobar')}), 400
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    campo_asignado = {'reviso': 'email_revisor', 'aprobo': 'email_aprobador', 'presidenta': 'email_presidenta'}.get(key)
    alternos = aprobadores_alternos()
    firma.pop('alterno_de', None)
    if campo_asignado:
        asignado = (o.get(campo_asignado) or '').strip().lower()
        firmante = (firma.get('email') or '').strip().lower()
        if asignado and firmante != asignado:
            if alternos.get(asignado) and firmante == alternos[asignado]:
                firma['alterno_de'] = asignado
            else:
                return jsonify({'ok': False, 'error': 'Esta etapa solo la puede firmar la persona asignada (' + asignado + ') o su alterno'}), 403
    es_cotizacion = o.get('tipo_doc') == 'cotizacion'
    if key == 'aprobo' and estado == 'aprobado' and es_cotizacion:
        # Solicitud de cotizacion: Compras la da por atendida cuando ya registro las cotizaciones
        if not (o.get('cotizaciones') or []):
            return jsonify({'ok': False, 'error': 'Primero registra al menos una cotización'}), 400
    elif key == 'aprobo' and estado == 'aprobado':
        # Primero se cotiza: con la cotizacion ya se sabe si pasa de $10,000
        if not (o.get('cotizaciones') or []):
            return jsonify({'ok': False, 'error': 'Primero registra la cotización de la requisición'}), 400
        # Compras decide si la requisicion pasa de $10,000 (de eso depende si firma Direccion)
        monto = d.get('mayor_10000')
        if monto not in ('Sí', 'No'):
            return jsonify({'ok': False, 'error': 'Indica si la requisición es mayor a $10,000'}), 400
        o['mayor_10000'] = monto
        firma['mayor_10000'] = monto
    if 'firmas' not in o or not isinstance(o['firmas'], dict):
        o['firmas'] = {}
    firma['estado'] = estado
    firma['comentario'] = comentario
    o['firmas'][key] = firma
    # Si la requisicion NO pasa de $10,000, Direccion no firma: al aprobar Compras
    # queda aprobada (se registra la etapa de Direccion como "no requerida").
    sin_direccion = (key == 'aprobo' and estado == 'aprobado' and (o.get('mayor_10000') == 'No' or es_cotizacion)
                     and not (isinstance(o['firmas'].get('presidenta'), dict) and o['firmas']['presidenta'].get('estado')))
    if sin_direccion:
        o['firmas']['presidenta'] = {
            'nombre': 'No requerida',
            'email': '', 'estado': 'aprobado', 'no_requerida': True,
            'fecha': firma.get('fecha', ''), 'serie': 'N/A',
            'comentario': ('Solicitud de cotización atendida por Compras' if es_cotizacion else
                           'Aprobada al firmar Compras'),
        }
    sb.update('requisiciones', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + rid)
    folio_txt = folio_prefijo(o) + str(o.get('folio') or 0).zfill(4)
    base_url = BASE_URL_PUBLICO
    link = base_url + '/?req=' + rid
    etapa_labels = {'reviso': 'tu supervisor', 'aprobo': 'Compras', 'presidenta': 'Dirección'}
    def avisar(destinatario, etapa_texto):
        destinatario = (destinatario or '').strip()
        if not destinatario:
            return
        es_compras = destinatario.lower() == (o.get('email_aprobador') or '').strip().lower()
        cuerpo = (
            '<p>Hola,</p><p>' + etapa_texto + ' <b>' + folio_txt + '</b>.</p>'
            + (_mayor_10000_html(o) if es_compras else '')
            + _justificacion_html(o)
            + ('<p><b>Comentario:</b> ' + comentario + '</p>' if comentario else '')
            + '<p><b>Solicitante:</b> ' + (o.get('solicitante') or '-') + '<br>'
            '<b>Planta:</b> ' + (o.get('planta') or '-') + '<br>'
            '<b>Departamento:</b> ' + (o.get('departamento') or '-') + '</p>'
            + _tabla_items_html(o) +
            '<p>Entra al sistema: <a href="' + link + '">' + link + '</a></p>'
        )
        enviar_correo(destinatario, doc_nombre(o) + ' ' + folio_txt, cuerpo, nombre_remitente=o.get('solicitante') or None)
        alterno = alternos.get(destinatario.lower())
        if alterno and destinatario.lower() != (o.get('solicitante_email') or '').strip().lower():
            enviar_correo(alterno, doc_nombre(o) + ' ' + folio_txt + ' (eres alterno de ' + destinatario + ')', cuerpo,
                          nombre_remitente=o.get('solicitante') or None)
    if estado == 'rechazado':
        avisar(o.get('solicitante_email'), 'Fue RECHAZADA por ' + etapa_labels.get(key, key))
        return jsonify({'ok': True})
    if key == 'reviso':
        avisar(o.get('email_aprobador'), 'Ya fue revisada: cotízala, indica si es mayor a $10,000 y apruébala (Compras)')
        avisar(o.get('solicitante_email'), 'Fue aprobada por tu supervisor. Falta: Compras')
    elif key == 'aprobo' and sin_direccion and es_cotizacion:
        avisar(o.get('solicitante_email'), 'Compras ya atendió tu solicitud de cotización. Revisa las cotizaciones en el sistema; si procede, conviértela en requisición de compra')
    elif key == 'aprobo' and sin_direccion:
        avisar(o.get('solicitante_email'), 'Ya quedó completamente aprobada')
        avisar(o.get('email_aprobador'), 'Quedó aprobada sin firma de Dirección (menor a $10,000). Ya puedes generar la PO de la requisición')
    elif key == 'aprobo':
        avisar(o.get('email_presidenta'), 'Ya fue aprobada por Compras y necesita tu visto bueno final')
        avisar(o.get('solicitante_email'), 'Fue aprobada por Compras. Falta: Dirección')
    elif key == 'presidenta':
        avisar(o.get('solicitante_email'), 'Ya quedó completamente aprobada')
        avisar(o.get('email_aprobador'), 'Ya quedó completamente aprobada por Dirección')
    return jsonify({'ok': True})

def _dibujar_alcance_trabajo(c, o):
    """Dibuja en una pagina el formato A6.I3.F7 ALCANCE DE TRABAJO (Rev. 00) con los datos de la requisicion."""
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import Paragraph
    from reportlab.lib.styles import ParagraphStyle
    from xml.sax.saxutils import escape

    at = o.get('alcance_trabajo') or {}
    W, H = letter
    m = 1.5*cm
    w = W - 2*m
    VERDE = colors.HexColor('#47D459')
    NEGRO = colors.black
    lab_w = 4.0*cm
    val_w = w - lab_w
    st_val = ParagraphStyle('v', fontName='Helvetica', fontSize=9, leading=11)
    st_lab = ParagraphStyle('l', fontName='Helvetica-Bold', fontSize=10, leading=12, textColor=colors.white, alignment=2)
    st_int = ParagraphStyle('i', fontName='Helvetica', fontSize=8.5, leading=11)

    def para(texto, estilo, ancho):
        p = Paragraph(texto, estilo)
        _, alto = p.wrap(ancho, 1000)
        return p, alto

    def fila(y, etiqueta, valor, alto_min=0.6*cm):
        pl, hl = para(etiqueta, st_lab, lab_w - 8)
        pv, hv = para(escape(valor or '').replace('\n', '<br/>'), st_val, val_w - 8)
        alto = max(alto_min, hl + 8, hv + 8)
        c.setFillColor(VERDE); c.setStrokeColor(NEGRO); c.setLineWidth(0.6)
        c.rect(m, y - alto, lab_w, alto, fill=1, stroke=1)
        c.rect(m + lab_w, y - alto, val_w, alto, fill=0, stroke=1)
        pl.drawOn(c, m + 4, y - 4 - hl)
        pv.drawOn(c, m + lab_w + 4, y - 4 - hv)
        return y - alto

    y = H - m
    # Encabezado: datos del documento
    for i, (k, v) in enumerate((('No. de Documento', 'A6.I3.F7'), ('Revisión:', '00'), ('Fecha:', '30/04/2025'))):
        c.setFont('Helvetica', 7); c.setFillColor(NEGRO)
        c.drawString(W - m - 5.2*cm, y - i*0.35*cm, k)
        c.drawRightString(W - m - 0.5*cm, y - i*0.35*cm, v)
    logo = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logo-adpack-formato.jpeg')
    if os.path.exists(logo):
        c.drawImage(logo, m, y - 2.6*cm, width=2.6*cm, height=2.13*cm, preserveAspectRatio=True, mask='auto')
    c.setFont('Helvetica-Bold', 24); c.setFillColor(NEGRO)
    c.drawString(m + 3.3*cm, y - 1.8*cm, 'ALCANCE DE TRABAJO')
    folio = folio_prefijo(o) + str(o.get('folio', '')).zfill(4)
    c.setFont('Helvetica', 7)
    c.drawRightString(W - m, y - 2.4*cm, 'Requisición ' + folio + ('  ·  ' + o.get('fecha', '') if o.get('fecha') else ''))
    y -= 3.0*cm

    pi, hi = para('Utilice este formato para proporcionar una explicación detallada del trabajo que se requiere por parte '
                  'del proveedor para garantizar que todas las partes involucradas estén de acuerdo con las expectativas.', st_int, w)
    pi.drawOn(c, m, y - hi)
    y -= hi + 0.7*cm

    y = fila(y, 'Nombre del proyecto:', at.get('proyecto', ''))
    y -= 0.5*cm
    y = fila(y, 'Justificación del trabajo:', o.get('justificacion', ''), 1.0*cm)
    y -= 0.5*cm
    y = fila(y, 'Especificaciones:<br/><font size="7">(material, dimensiones)</font>', at.get('especificaciones', ''), 1.0*cm)

    # Dibujos o imagenes: ocupan lo que queda arriba de las firmas
    alto_firmas = 0.55*cm + 2.0*cm
    y_fin = m + alto_firmas
    alto_dib = y - y_fin
    c.setFillColor(VERDE); c.setStrokeColor(NEGRO)
    c.rect(m, y_fin, lab_w, alto_dib, fill=1, stroke=1)
    c.rect(m + lab_w, y_fin, val_w, alto_dib, fill=0, stroke=1)
    pl, hl = para('Dibujos o imágenes:<br/><font size="7">(referencias y/o ayudas visuales del trabajo a realizar)</font>', st_lab, lab_w - 8)
    pl.drawOn(c, m + 4, y - 4 - hl)

    imgs = []
    for a in (at.get('imagenes') or [])[:6]:
        try:
            r = requests.get(SB_URL + '/storage/v1/object/' + ADJ_BUCKET + '/' + a['ruta'], headers=_storage_headers(), timeout=30)
            if r.status_code == 200:
                imgs.append(ImageReader(io.BytesIO(r.content)))
        except Exception as e:
            print('[alcance pdf] imagen', a.get('ruta'), e)
    if imgs:
        cols = 1 if len(imgs) == 1 else 2
        filas = (len(imgs) + cols - 1) // cols
        pad = 0.25*cm
        cw = (val_w - pad) / cols
        ch = (alto_dib - pad) / filas
        for i, img in enumerate(imgs):
            fx = m + lab_w + pad + (i % cols) * cw
            fy = y - pad - (i // cols + 1) * ch
            iw, ih = img.getSize()
            k = min((cw - pad) / iw, (ch - pad - 0.1*cm) / ih)
            dw, dh = iw * k, ih * k
            c.drawImage(img, fx + (cw - pad - dw) / 2, fy + (ch - pad - dh) / 2, width=dw, height=dh)
            # Letra de referencia (A, B, C...) como en el formato
            c.setFillColor(colors.white); c.setStrokeColor(NEGRO); c.setLineWidth(0.6)
            c.rect(fx, fy + ch - pad - 0.6*cm, 0.55*cm, 0.6*cm, fill=1, stroke=1)
            c.setFillColor(NEGRO); c.setFont('Helvetica', 12)
            c.drawCentredString(fx + 0.275*cm, fy + ch - pad - 0.45*cm, chr(65 + i))

    # Firmas: Elaboro (realizo), Reviso (reviso), Proveedor (en papel)
    firmas = o.get('firmas') or {}
    sw = w / 3
    yh = y_fin
    for i, (titulo, clave) in enumerate((('Elaboró:', 'realizo'), ('Revisó:', 'reviso'),
                                          ('Proveedor <font size="7">(en caso de ser requerido)</font>', None))):
        sx = m + i * sw
        c.setFillColor(VERDE); c.setStrokeColor(NEGRO)
        c.rect(sx, yh - 0.55*cm, sw, 0.55*cm, fill=1, stroke=1)
        c.rect(sx, m, sw, yh - 0.55*cm - m, fill=0, stroke=1)
        pt, ht = para(titulo, ParagraphStyle('t', parent=st_lab, alignment=1), sw - 6)
        pt.drawOn(c, sx + 3, yh - 0.55*cm + (0.55*cm - ht) / 2 + 1)
        sig = firmas.get(clave) if clave else None
        if isinstance(sig, dict) and sig.get('nombre') and not sig.get('no_requerida'):
            c.setFont('Helvetica-Bold', 8); c.setFillColor(colors.HexColor('#1a5c2a'))
            c.drawCentredString(sx + sw/2, m + 0.9*cm, sig.get('nombre', ''))
            c.setFont('Helvetica', 6)
            c.drawCentredString(sx + sw/2, m + 0.6*cm, '[v] FIRMA ELECTRONICA VALIDA')
        c.setFont('Helvetica', 7); c.setFillColor(NEGRO)
        c.drawCentredString(sx + sw/2, m + 0.15*cm, 'Nombre y firma')


@app.route('/api/requisicion/<rid>/alcance-pdf')
def requisicion_alcance_pdf(rid):
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas as pdfcanvas
    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])
    if not o.get('alcance_trabajo'):
        return jsonify({'error': 'Esta requisición no tiene Alcance de Trabajo'}), 404
    buf = io.BytesIO()
    c = pdfcanvas.Canvas(buf, pagesize=letter)
    _dibujar_alcance_trabajo(c, o)
    c.save(); buf.seek(0)
    return send_file(buf, mimetype='application/pdf',
                     download_name='Alcance_' + folio_prefijo(o) + str(o.get('folio', '')).zfill(4) + '.pdf',
                     as_attachment=False)


@app.route('/api/requisicion/<rid>/pdf')
def requisicion_pdf(rid):
    from reportlab.lib.pagesizes import letter
    from reportlab.lib import colors
    from reportlab.lib.units import cm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.pdfgen import canvas as pdfcanvas

    rows = sb.select('requisiciones', select='data', id='eq.' + rid)
    if not rows:
        return jsonify({'error': 'No encontrado'}), 404
    o = json.loads(rows[0]['data'])

    buf = io.BytesIO()
    W, H = letter
    c = pdfcanvas.Canvas(buf, pagesize=letter)
    margin = 1.5*cm
    w = W - 2*margin
    GREEN = colors.HexColor('#1a5c2a')
    BLACK = colors.black
    GRAY  = colors.HexColor('#888888')
    LGRAY = colors.HexColor('#cccccc')

    def txt(t, x, yy, size=8, bold=False, color=BLACK, align='left'):
        c.setFont('Helvetica-Bold' if bold else 'Helvetica', size)
        c.setFillColor(color)
        if align == 'center':
            c.drawCentredString(x, yy, str(t or ''))
        elif align == 'right':
            c.drawRightString(x, yy, str(t or ''))
        else:
            c.drawString(x, yy, str(t or ''))

    y = H - margin

    # ── LOGO ──
    c.setStrokeColor(GREEN); c.setLineWidth(1.5)
    c.rect(margin, y-1.2*cm, 2.5*cm, 1.3*cm)
    c.setFont('Helvetica-Bold', 14); c.setFillColor(GREEN)
    c.drawString(margin+4, y-0.5*cm, 'ad')
    c.setFont('Helvetica-Bold', 8); c.setFillColor(GREEN)
    c.drawString(margin+4, y-0.9*cm, 'AD-PACK')

    # ── TITLE ──
    c.setFont('Helvetica-Bold', 13); c.setFillColor(BLACK)
    c.drawCentredString(W/2, y-0.35*cm, 'Solicitud de cotización' if o.get('tipo_doc') == 'cotizacion' else 'Requisición de compra')

    # ── DOC INFO top-right ──
    folio = str(o.get('folio', '')).zfill(4)
    bx = margin + w - 4.5*cm
    c.setStrokeColor(LGRAY); c.setLineWidth(0.5)
    c.rect(bx, y-1.2*cm, 4.5*cm, 1.3*cm)
    c.line(bx, y-0.4*cm, bx+4.5*cm, y-0.4*cm)
    c.line(bx+2.2*cm, y-1.2*cm, bx+2.2*cm, y)
    txt('No. de Documento', bx+4, y-0.15*cm, 6, True)
    txt('Revisión', bx+2.2*cm+4, y-0.15*cm, 6, True)
    txt(folio_prefijo(o) + folio, bx+4, y-0.75*cm, 9, True, GREEN)
    txt(o.get('fecha', ''), bx+2.2*cm+4, y-0.75*cm, 7)

    y -= 1.4*cm

    # ── ROW 1: Fecha / Solicitante / Planta / Depto ──
    c.setStrokeColor(LGRAY); c.setLineWidth(0.5)
    row_h = 0.55*cm
    c.rect(margin, y-row_h, w, row_h)
    cols = [2.5*cm, w*0.35, w*0.55, w*0.75]
    for cx in cols:
        c.line(margin+cx, y, margin+cx, y-row_h)
    txt('FECHA:', margin+4, y-row_h+4, 7, True)
    txt(o.get('fecha',''), margin+1.2*cm, y-row_h+4, 7)
    txt('SOLICITANTE:', margin+cols[0]+4, y-row_h+4, 7, True)
    txt(o.get('solicitante',''), margin+cols[0]+2.3*cm, y-row_h+4, 7)
    txt('PLANTA:', margin+cols[1]+4, y-row_h+4, 7, True)
    txt(o.get('planta',''), margin+cols[1]+1.4*cm, y-row_h+4, 7)
    txt('DEPARTAMENTO:', margin+cols[2]+4, y-row_h+4, 7, True)
    txt(o.get('departamento',''), margin+cols[2]+2.5*cm, y-row_h+4, 7)

    y -= row_h

    # ── ROW 2: Tipo solicitud ──
    c.rect(margin, y-row_h, w, row_h)
    c.line(margin+w*0.55, y, margin+w*0.55, y-row_h)
    tipo = o.get('tipo', 'Normal')
    txt('TIPO DE SOLICITUD:', margin+4, y-row_h+4, 7, True)
    txt('[v]' if tipo=='Normal' else '[ ]', margin+3.8*cm, y-row_h+4, 7)
    txt('Normal', margin+4.4*cm, y-row_h+4, 7)
    txt('[v]' if tipo=='Urgente' else '[ ]', margin+5.5*cm, y-row_h+4, 7)
    txt('Urgente', margin+6.1*cm, y-row_h+4, 7, False, colors.HexColor('#c62828'))
    servicio = o.get('servicio', '')
    sx = margin + w*0.55
    txt('SERVICIO:', sx+4, y-row_h+4, 7, True)
    for _i, _sv in enumerate(('Planta', 'Máquina', 'Proyecto')):
        _x = sx + 1.6*cm + _i*2.3*cm
        txt('[v]' if servicio == _sv else '[ ]', _x, y-row_h+4, 7)
        txt(_sv, _x+0.6*cm, y-row_h+4, 7)

    y -= row_h + 0.1*cm

    # ── TABLE HEADER ──
    # Sin columnas de proveedor sugerido/alterno: la descripcion toma el espacio libre
    col_widths = [0.55*cm, 1.4*cm, 1.5*cm, 0, 4.2*cm]
    col_widths[3] = w - sum(col_widths)
    col_x = [margin]
    for cw in col_widths[:-1]:
        col_x.append(col_x[-1] + cw)

    hdr_h = 1.0*cm
    c.setFillColor(colors.HexColor('#e8f5e9'))
    c.rect(margin, y-hdr_h, w, hdr_h, fill=1, stroke=1)
    c.setStrokeColor(LGRAY)
    for cx in col_x[1:]:
        c.line(cx, y, cx, y-hdr_h)

    headers = ['#','CANTIDAD','UNIDAD\n(pieza,caja,\nmetros,litros,\nrollos etc.)','DESCRIPCIÓN\n(nombre,modelo,marca,\nNo.catálogo,color,medidas)','APLICACIÓN\nO USO']
    c.setFont('Helvetica-Bold', 6); c.setFillColor(BLACK)
    for i, (htext, cx, cw) in enumerate(zip(headers, col_x, col_widths)):
        lines = htext.split('\n')
        ly = y - 0.15*cm
        for ln in lines:
            c.drawCentredString(cx + cw/2, ly, ln)
            ly -= 0.22*cm

    y -= hdr_h

    # ── TABLE ROWS (10 items) ──
    items = o.get('items', [{}]*10)
    while len(items) < 10:
        items.append({})

    row_h_item = 0.7*cm
    for idx, item in enumerate(items[:10]):
        ry = y - row_h_item
        if idx % 2 == 0:
            c.setFillColor(colors.HexColor('#fafffe'))
        else:
            c.setFillColor(colors.white)
        c.rect(margin, ry, w, row_h_item, fill=1, stroke=0)
        c.setStrokeColor(LGRAY); c.setLineWidth(0.4)
        c.rect(margin, ry, w, row_h_item, fill=0, stroke=1)
        for cx in col_x[1:]:
            c.line(cx, y, cx, ry)

        c.setFont('Helvetica', 7); c.setFillColor(BLACK)
        cy = ry + row_h_item*0.35
        c.drawCentredString(col_x[0]+col_widths[0]/2, cy, str(idx+1))
        c.drawCentredString(col_x[1]+col_widths[1]/2, cy, str(item.get('cantidad','')))
        c.drawCentredString(col_x[2]+col_widths[2]/2, cy, str(item.get('unidad','')))
        c.drawString(col_x[3]+3, cy, str(item.get('descripcion',''))[:90])
        c.drawString(col_x[4]+3, cy, str(item.get('aplicacion',''))[:40])
        y -= row_h_item

    y -= 0.2*cm

    # ── JUSTIFICACIÓN ──
    c.setStrokeColor(LGRAY); c.setLineWidth(0.5)
    just_h = 2.0*cm
    c.rect(margin, y-just_h, w, just_h)
    txt('JUSTIFICACIÓN (necesidad de la compra del material):', margin+4, y-0.25*cm, 7, True)
    just_txt = o.get('justificacion', '')
    c.setFont('Helvetica', 8); c.setFillColor(BLACK)
    # wrap text
    words = just_txt.split()
    line_txt = ''; ly = y - 0.55*cm; max_w = w - 10
    from reportlab.pdfbase.pdfmetrics import stringWidth
    for word in words:
        test = line_txt + (' ' if line_txt else '') + word
        if stringWidth(test, 'Helvetica', 8) < max_w:
            line_txt = test
        else:
            if line_txt: c.drawString(margin+4, ly, line_txt)
            line_txt = word; ly -= 0.35*cm
    if line_txt: c.drawString(margin+4, ly, line_txt)

    y -= just_h + 0.5*cm

    # ── FIRMAS ──
    sig_w = w / 3
    firmas = o.get('firmas', {})
    labels = ['Realizó (Nombre y firma)', 'Revisó (Nombre y firma)', 'Aprobó (Nombre y firma)']
    keys   = ['realizo', 'reviso', 'aprobo']
    for i, (label, key) in enumerate(zip(labels, keys)):
        sx = margin + i * sig_w
        c.setStrokeColor(BLACK); c.setLineWidth(0.8)
        c.line(sx+0.5*cm, y, sx+sig_w-0.5*cm, y)
        sig = firmas.get(key, {})
        if isinstance(sig, dict) and sig.get('nombre'):
            c.setFont('Helvetica-Bold', 7); c.setFillColor(GREEN)
            c.drawString(sx+0.5*cm, y+0.15*cm, ('No requerida' if sig.get('no_requerida') else sig.get('nombre','')))
            c.setFont('Helvetica', 6); c.setFillColor(GREEN)
            c.drawString(sx+0.5*cm, y-0.3*cm, 'NO REQUERIDA' if sig.get('no_requerida') else '[v] FIRMA ELECTRONICA VALIDA')
        c.setFont('Helvetica-Bold', 7); c.setFillColor(BLACK)
        c.drawCentredString(sx+sig_w/2, y-1.1*cm, label)

    # Footer
    c.setFont('Helvetica', 6); c.setFillColor(GRAY)
    c.drawRightString(margin+w, margin+0.3*cm, 'A9.F5 Rev. 01')

    # Servicio maquina o proyecto: el Alcance de Trabajo (A6.I3.F7) sale como documento aparte
    # en la hoja siguiente, para que Compras lo imprima junto con la requisicion
    if o.get('alcance_trabajo'):
        c.showPage()
        _dibujar_alcance_trabajo(c, o)

    c.save(); buf.seek(0)
    return send_file(buf, mimetype='application/pdf',
                     download_name=folio_prefijo(o) + folio + '.pdf',
                     as_attachment=False)


@app.route('/api/refacciones', methods=['GET'])
def api_get_refacciones():
    rows = sb.select('refacciones', select='*', order='seccion.asc,nombre.asc')
    return jsonify(rows)

@app.route('/api/refacciones', methods=['POST'])
def api_create_refaccion():
    d = request.json
    # Numero de parte / QR: solo se genera si el usuario eligio categoria,
    # clasificacion y proveedor (codigos del catalogo). Es opcional y no
    # afecta a las refacciones existentes, que conservan numero_parte=''.
    numero_parte = ''
    planta_cod = d.get('planta_cod', '')
    grupo = d.get('grupo', '')
    categoria_qr = d.get('categoria_qr', '')
    prov_cod = d.get('proveedor_cod', '')
    if planta_cod and grupo and categoria_qr and prov_cod:
        try:
            numero_parte = _build_numero_parte(planta_cod, grupo, categoria_qr, prov_cod)
        except ValueError as e:
            return jsonify({'error': str(e)}), 409
    nueva = sb.insert('refacciones', {
        'nombre': d.get('nombre',''), 'descripcion': d.get('descripcion',''),
        'marca': d.get('marca',''), 'modelo': d.get('modelo',''),
        'categoria': d.get('categoria',''), 'criticidad': d.get('criticidad','MEDIA'),
        'seccion': d.get('seccion',''), 'cant_min': int(d.get('cant_min',1)),
        'stock_actual': int(d.get('stock_actual',0)), 'tiempo_entrega': d.get('tiempo_entrega',''),
        'proveedor': d.get('proveedor',''), 'ubicacion': d.get('ubicacion',''),
        'costo': float(d.get('costo',0)), 'notas': d.get('notas',''),
        'foto_b64': d.get('foto_b64',''), 'imagen_url': d.get('imagen_url',''),
        'numero_parte': numero_parte, 'estante_nombre': d.get('estante_nombre',''),
    })
    return jsonify({'ok': True, 'id': nueva[0]['id'], 'numero_parte': numero_parte})

@app.route('/api/refacciones/<int:ref_id>', methods=['PUT'])
def api_update_refaccion(ref_id):
    d = request.json
    # Patch parcial (solo foto_b64)
    if d.get('_patch'):
        data = {}
        for col in ['foto_b64','imagen_url','stock_actual','cant_min']:
            if col in d: data[col] = d[col]
        if data:
            data['updated_at'] = datetime.datetime.now().isoformat()
            sb.update('refacciones', data, return_rows=False, id='eq.' + str(ref_id))
        return jsonify({'ok': True})

    # Numero de parte: SOLO se asigna si la refaccion aun no tiene uno.
    # Si ya tiene, se conserva tal cual (nunca se sobreescribe/regenera).
    rows = sb.select('refacciones', select='numero_parte,foto_b64', id='eq.' + str(ref_id))
    row = rows[0] if rows else None
    numero_parte_actual = row['numero_parte'] if row else ''
    numero_parte_final = numero_parte_actual
    if not numero_parte_actual:
        planta_cod = d.get('planta_cod', '')
        grupo = d.get('grupo', '')
        categoria_qr = d.get('categoria_qr', '')
        prov_cod = d.get('proveedor_cod', '')
        if planta_cod and grupo and categoria_qr and prov_cod:
            try:
                numero_parte_final = _build_numero_parte(planta_cod, grupo, categoria_qr, prov_cod)
            except ValueError as e:
                return jsonify({'error': str(e)}), 409

    # Foto: si no llega una foto NUEVA en el request, se conserva la que ya
    # habia en la base de datos (nunca se borra por omision/bug del frontend).
    foto_b64_final = d.get('foto_b64') or (row['foto_b64'] if row else '')

    sb.update('refacciones', {
        'nombre': d.get('nombre',''), 'descripcion': d.get('descripcion',''),
        'marca': d.get('marca',''), 'modelo': d.get('modelo',''),
        'categoria': d.get('categoria',''), 'criticidad': d.get('criticidad','MEDIA'),
        'seccion': d.get('seccion',''), 'cant_min': int(d.get('cant_min',1)),
        'stock_actual': int(d.get('stock_actual',0)), 'tiempo_entrega': d.get('tiempo_entrega',''),
        'proveedor': d.get('proveedor',''), 'ubicacion': d.get('ubicacion',''),
        'costo': float(d.get('costo',0)), 'notas': d.get('notas',''),
        'foto_b64': foto_b64_final, 'imagen_url': d.get('imagen_url',''),
        'numero_parte': numero_parte_final, 'estante_nombre': d.get('estante_nombre',''),
        'updated_at': datetime.datetime.now().isoformat(),
    }, return_rows=False, id='eq.' + str(ref_id))
    return jsonify({'ok': True, 'numero_parte': numero_parte_final})

@app.route('/api/refacciones/<int:ref_id>', methods=['DELETE'])
def api_delete_refaccion(ref_id):
    sb.delete('refacciones', return_rows=False, id='eq.' + str(ref_id))
    return jsonify({'ok': True})


# ---------------------------------------------------------------
# Generación de número de parte / QR (solo para refacciones NUEVAS)
# Basado en el catálogo de categorías/clasificaciones/proveedores
# de "base_para__QR.xlsx". No afecta refacciones ya existentes.
# ---------------------------------------------------------------

_LETRAS_PROVEEDOR = "ABCDEFGHIJKLMN" + "Ñ" + "OPQRSTUVWXYZ"

def _todos_proveedores():
    """Combina el catalogo fijo de proveedores (qr_catalog.py) con los
    proveedores agregados dinamicamente desde la app (tabla proveedores_extra)."""
    combinado = dict(QR_PROVEEDORES)
    rows = sb.select('proveedores_extra', select='codigo,nombre')
    for r in rows:
        combinado[r['codigo']] = r['nombre']
    return combinado

def _siguiente_codigo_proveedor():
    """Genera el siguiente codigo libre (letra+numero) siguiendo la misma
    secuencia del catalogo fijo: A0..A9, B0..B9, ..., N0..N9, Ñ0..Ñ9, O0..O9, ..."""
    usados = set(QR_PROVEEDORES.keys())
    rows = sb.select('proveedores_extra', select='codigo')
    usados |= {r['codigo'] for r in rows}
    for letra in _LETRAS_PROVEEDOR:
        for digito in range(10):
            cod = f"{letra}{digito}"
            if cod not in usados:
                return cod
    raise ValueError("Se agotaron los codigos de proveedor disponibles")

@app.route('/api/proveedores', methods=['POST'])
def api_add_proveedor():
    """Registra un proveedor nuevo escrito a mano en el formulario de
    Nueva Refaccion (opcion 'Agregar proveedor...') para que a partir de
    ese momento aparezca como opcion normal del catalogo de proveedores,
    con su propio codigo letra+numero igual que los proveedores fijos."""
    d = request.get_json(force=True) or {}
    nombre = (d.get('nombre') or '').strip()
    if not nombre:
        return jsonify({'error': 'Falta el nombre del proveedor'}), 400
    todos = _todos_proveedores()
    nombre_norm = _norm(nombre)
    for cod, nom in todos.items():
        if _norm(nom) == nombre_norm:
            return jsonify({'ok': True, 'codigo': cod, 'nombre': nom, 'existente': True})
    codigo = _siguiente_codigo_proveedor()
    sb.insert('proveedores_extra', {'codigo': codigo, 'nombre': nombre}, return_rows=False)
    return jsonify({'ok': True, 'codigo': codigo, 'nombre': nombre, 'existente': False})

@app.route('/api/qr-catalogo', methods=['GET'])
def api_qr_catalogo():
    proveedores = _todos_proveedores()
    return jsonify({'grupos': QR_GRUPOS, 'planta': QR_PLANTA, 'proveedores': proveedores})

@app.route('/api/estantes', methods=['GET'])
def api_list_estantes():
    rows = sb.select('estantes', select='nombre')
    nombres = sorted((r['nombre'] for r in rows), key=lambda s: s.lower())
    return jsonify({'estantes': nombres})

@app.route('/api/estantes', methods=['POST'])
def api_add_estante():
    """Registra un nombre de estante escrito a mano (opcion 'Agregar estante...')
    para que quede disponible como opcion normal la proxima vez."""
    d = request.get_json(force=True) or {}
    nombre = (d.get('nombre') or '').strip()
    if not nombre:
        return jsonify({'error': 'Falta el nombre del estante'}), 400
    existentes = sb.select('estantes', select='nombre')
    for e in existentes:
        if e['nombre'].strip().lower() == nombre.lower():
            return jsonify({'ok': True, 'nombre': e['nombre'], 'existente': True})
    sb.insert('estantes', {'nombre': nombre}, return_rows=False)
    return jsonify({'ok': True, 'nombre': nombre, 'existente': False})



def _build_numero_parte(planta_cod, grupo, categoria, prov_cod):
    """Genera un numero_parte de 8 caracteres:
       [Planta/Condicion 2][Categoria fija=8][Proveedor 2][Codigo categoria+consecutivo 3]
       Ejemplo: A08C0241 = A0 (CONDICION NORMAL) + 8 (fijo, Mantenimiento)
                + C0 (proveedor) + 241 (Electrico|Fusible=240-259, consecutivo 1)
       El consecutivo se reserva dentro del rango [desde,hasta] de la categoria,
       compartido entre TODOS los proveedores de esa categoria (asi lo definio
       generador_QR.xlsx). Se usa el primer numero libre del rango."""
    if planta_cod not in QR_PLANTA:
        raise ValueError(f"Codigo de planta/condicion invalido: {planta_cod}")
    if grupo not in QR_GRUPOS or categoria not in QR_GRUPOS[grupo]:
        raise ValueError(f"Categoria invalida: {grupo} / {categoria}")
    if prov_cod not in _todos_proveedores():
        raise ValueError(f"Codigo de proveedor invalido: {prov_cod}")
    rango = QR_GRUPOS[grupo][categoria]
    desde, hasta = rango['desde'], rango['hasta']
    rows = sb.select('refacciones', select='numero_parte')
    usados = set()
    for r in rows:
        try:
            np = r['numero_parte'] or ''
            if len(np) != 8:
                continue
            n = int(np[-3:])
            if desde <= n <= hasta:
                usados.add(n)
        except (ValueError, TypeError, IndexError):
            continue
    for n in range(desde, hasta + 1):
        if n not in usados:
            return f"{planta_cod}{QR_CATEGORIA_FIJA}{prov_cod}{n:03d}"
    raise ValueError(f"Se agotaron los codigos disponibles para {grupo} / {categoria} ({desde}-{hasta})")




@app.route('/api/refacciones/preview-numero', methods=['GET'])
def api_preview_numero_parte():
    planta_cod = request.args.get('planta_cod', '')
    grupo = request.args.get('grupo', '')
    categoria = request.args.get('categoria', '')
    prov_cod = request.args.get('proveedor_cod', '')
    if not (planta_cod and grupo and categoria and prov_cod):
        return jsonify({'error': 'Faltan planta_cod, grupo, categoria o proveedor_cod'}), 400
    try:
        numero = _build_numero_parte(planta_cod, grupo, categoria, prov_cod)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    return jsonify({'numero_parte': numero})


@app.route('/api/refacciones/export/excel-a9f2', methods=['GET'])
def export_refacciones_excel_a9f2():
    rows = sb.select('refacciones', select='*', order='seccion.asc,nombre.asc')

    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.drawing.image import Image as XLImage
    from datetime import date
    from PIL import Image as PILImage

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Refacciones A9-F2"

    GREEN_DARK = PatternFill("solid", fgColor="1F5C2E")
    GREEN_MED  = PatternFill("solid", fgColor="2E7D32")
    GREEN_LIGHT= PatternFill("solid", fgColor="C8E6C9")
    RED_FILL   = PatternFill("solid", fgColor="C62828")
    ORG_FILL   = PatternFill("solid", fgColor="E65100")
    GRAY_LIGHT = PatternFill("solid", fgColor="F5F5F5")
    WHITE_FILL = PatternFill("solid", fgColor="FFFFFF")
    thin = Side(style="thin", color="BDBDBD")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    NCOLS = 13
    last_col = get_column_letter(NCOLS)

    ws.merge_cells(f"A1:{last_col}1")
    ws["A1"] = "LISTA DE REFACCIONES — AD-PACK  |  Formato A9-F2 Rev.01"
    ws["A1"].font = Font(bold=True, color="FFFFFF", size=13)
    ws["A1"].fill = GREEN_DARK
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    ws.merge_cells("A2:D2"); ws["A2"] = "Área:  Mantenimiento / Termoformado"
    ws.merge_cells("E2:H2"); ws["E2"] = "Responsable:  _________________"
    ws.merge_cells("I2:J2"); ws["I2"] = "Revisión:  01"
    ws.merge_cells(f"K2:{last_col}2"); ws["K2"] = f"Fecha:  {date.today()}"
    for cell in ["A2","E2","I2","K2"]:
        ws[cell].font = Font(bold=True, size=9, color="FFFFFF")
        ws[cell].fill = GREEN_MED
        ws[cell].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[2].height = 18

    headers = ["ITEM","(N) NORMAL\n(C) CRÍTICA","DESCRIPCIÓN","NÚMERO DE PARTE\n/ MODELO","UBICACIÓN",
               "STATUS","MÁXIMO","MÍNIMO","PUNTO DE\nREORDEN","INVENTARIO\nREAL",
               "TIEMPO DE ENTREGA\nDEL PROVEEDOR","EQUIPOS A LOS\nQUE PERTENECE","IMAGEN"]
    col_w = [6, 10, 34, 20, 18, 9, 9, 9, 10, 10, 16, 20, 14]
    for i, (h, w) in enumerate(zip(headers, col_w), 1):
        c = ws.cell(row=3, column=i, value=h)
        c.font = Font(bold=True, color="FFFFFF", size=9)
        c.fill = GREEN_MED
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[3].height = 28

    sections = {}
    for r in rows:
        sections.setdefault(r["seccion"] or "Sin sección", []).append(r)

    row_num = 4
    num = 1
    for sec, items in sections.items():
        ws.merge_cells(f"A{row_num}:{last_col}{row_num}")
        ws[f"A{row_num}"] = f"  ▌ {sec.upper()}"
        ws[f"A{row_num}"].font = Font(bold=True, color="FFFFFF", size=10)
        ws[f"A{row_num}"].fill = GREEN_MED
        ws.row_dimensions[row_num].height = 18
        row_num += 1

        for r in items:
            fill = GRAY_LIGHT if num % 2 == 0 else WHITE_FILL
            nc = "C" if (r["criticidad"] or "MEDIA") == "ALTA" else "N"
            if r["stock_actual"] <= 0:
                status, status_fill = "AGOTADO", RED_FILL
            elif r["stock_actual"] <= r["cant_min"]:
                status, status_fill = "BAJO", ORG_FILL
            else:
                status, status_fill = "OK", PatternFill("solid", fgColor="2E7D32")
            num_parte_modelo = r["numero_parte"] or r["modelo"] or ""

            vals = [num, nc, r["nombre"] or "", num_parte_modelo, r["ubicacion"] or "",
                    status, "", r["cant_min"], "", r["stock_actual"],
                    r["tiempo_entrega"] or "", r["seccion"] or "", ""]
            for col, val in enumerate(vals, 1):
                cell = ws.cell(row=row_num, column=col, value=val)
                cell.border = border
                cell.font = Font(size=9)
                cell.alignment = Alignment(vertical="center", wrap_text=True,
                                           horizontal="center" if col in [1,2,6,7,8,9,10] else "left")
                cell.fill = fill
            ws.cell(row=row_num, column=2).fill = RED_FILL if nc=="C" else PatternFill("solid", fgColor="2E7D32")
            ws.cell(row=row_num, column=2).font = Font(bold=True, color="FFFFFF", size=9)
            ws.cell(row=row_num, column=6).fill = status_fill
            ws.cell(row=row_num, column=6).font = Font(bold=True, color="FFFFFF", size=9)

            ws.row_dimensions[row_num].height = 60
            # Imagen (foto subida o URL) embebida en la celda de IMAGEN
            try:
                raw = None
                if r["foto_b64"]:
                    raw = base64.b64decode(r["foto_b64"])
                elif r["imagen_url"]:
                    resp = _requests.get(r["imagen_url"], timeout=4)
                    if resp.status_code == 200:
                        raw = resp.content
                if raw:
                    pil_img = PILImage.open(io.BytesIO(raw)).convert("RGB")
                    pil_img.thumbnail((80, 80))
                    img_buf = io.BytesIO()
                    pil_img.save(img_buf, format="PNG")
                    img_buf.seek(0)
                    xl_img = XLImage(img_buf)
                    ws.add_image(xl_img, f"{last_col}{row_num}")
            except Exception:
                pass

            row_num += 1
            num += 1

    ws.merge_cells(f"A{row_num}:{last_col}{row_num}")
    ws[f"A{row_num}"] = "  (N) Normal | (C) Crítica | STATUS: OK / BAJO / AGOTADO | MÁXIMO y PUNTO DE REORDEN: pendientes de definir"
    ws[f"A{row_num}"].font = Font(italic=True, size=8, color="555555")
    ws[f"A{row_num}"].fill = GREEN_LIGHT

    ws.freeze_panes = "A4"

    buf = io.BytesIO()
    wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"A9-F2_Refacciones_{date.today()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route('/api/refacciones/export/excel', methods=['GET'])
def export_refacciones_excel():
    rows = sb.select('refacciones', select='*', order='seccion.asc,nombre.asc')

    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from datetime import date

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Refacciones"

    GREEN_DARK  = PatternFill("solid", fgColor="1F5C2E")
    GREEN_MED   = PatternFill("solid", fgColor="2E7D32")
    GREEN_LIGHT = PatternFill("solid", fgColor="C8E6C9")
    GRAY_LIGHT  = PatternFill("solid", fgColor="F5F5F5")
    RED_FILL    = PatternFill("solid", fgColor="C62828")
    ORG_FILL    = PatternFill("solid", fgColor="E65100")
    GREEN_FILL  = PatternFill("solid", fgColor="2E7D32")
    thin = Side(style="thin", color="BDBDBD")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Title row
    ws.merge_cells("A1:M1")
    ws["A1"] = "LISTA DE REFACCIONES  —  ALMACÉN MANTENIMIENTO  |  AD-PACK  Termoformado"
    ws["A1"].font = Font(bold=True, color="FFFFFF", size=13)
    ws["A1"].fill = GREEN_DARK
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 28

    # Subtitle row
    ws.merge_cells("A2:D2"); ws["A2"] = f"Área:  Mantenimiento / Termoformado"
    ws.merge_cells("E2:H2"); ws["E2"] = "Responsable:  _________________"
    ws.merge_cells("I2:J2"); ws["I2"] = "Revisión:  00"
    ws.merge_cells("K2:M2"); ws["K2"] = f"Fecha:  {date.today()}"
    for cell in ["A2","E2","I2","K2"]:
        ws[cell].font = Font(bold=True, size=9, color="FFFFFF")
        ws[cell].fill = GREEN_MED
        ws[cell].alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ws.row_dimensions[2].height = 18

    # Header row
    headers = ["#","REFACCION / DESCRIPCION","MARCA","MODELO","CATEGORIA","CRITICIDAD","SECCION","CANT.MIN.","STOCK ACT.","T. ENTREGA","PROVEEDOR","UBICACION ALMACEN"]
    col_w   = [5, 38, 18, 16, 14, 12, 20, 7, 7, 12, 22, 22]
    for i, (h, w) in enumerate(zip(headers, col_w), 1):
        c = ws.cell(row=3, column=i, value=h)
        c.font = Font(bold=True, color="FFFFFF", size=9)
        c.fill = GREEN_MED
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.row_dimensions[3].height = 30

    # Group by section
    sections = {}
    for r in rows:
        sec = r["seccion"] or "Sin sección"
        sections.setdefault(sec, []).append(r)

    row_num = 4
    num = 1
    for sec, items in sections.items():
        # Section header
        ws.merge_cells(f"A{row_num}:M{row_num}")
        ws[f"A{row_num}"] = f"  ▌ {sec.upper()}"
        ws[f"A{row_num}"].font = Font(bold=True, color="FFFFFF", size=10)
        ws[f"A{row_num}"].fill = GREEN_MED
        ws[f"A{row_num}"].alignment = Alignment(horizontal="left", vertical="center")
        ws.row_dimensions[row_num].height = 18
        row_num += 1

        for r in items:
            fill = GRAY_LIGHT if num % 2 == 0 else PatternFill("solid", fgColor="FFFFFF")
            crit = r["criticidad"] or "MEDIA"
            crit_fill = RED_FILL if crit=="ALTA" else (ORG_FILL if crit=="MEDIA" else GREEN_FILL)

            vals = [num, r["nombre"], r["marca"] or "", r["modelo"] or "",
                    r["categoria"] or "", crit, r["seccion"] or "",
                    r["cant_min"], r["stock_actual"],
                    r["tiempo_entrega"] or "", r["proveedor"] or "",
                    r["ubicacion"] or ""]

            for col, val in enumerate(vals, 1):
                cell = ws.cell(row=row_num, column=col, value=val)
                cell.border = border
                cell.font = Font(size=9)
                cell.alignment = Alignment(vertical="center", wrap_text=True,
                                           horizontal="center" if col in [1,8,9] else "left")
                if col == 6:
                    cell.fill = crit_fill
                    cell.font = Font(bold=True, color="FFFFFF", size=9)
                else:
                    cell.fill = fill

            # Stock bajo warning
            if r["stock_actual"] <= r["cant_min"]:
                ws.cell(row=row_num, column=9).font = Font(bold=True, color="C62828", size=9)

            ws.row_dimensions[row_num].height = 16
            row_num += 1
            num += 1

    # Footer
    ws.merge_cells(f"A{row_num}:M{row_num}")
    ws[f"A{row_num}"] = "  🔴 ALTA = Paro de producción    |    🟡 MEDIA = Afecta eficiencia    |    🟢 BAJA = Preventivo"
    ws[f"A{row_num}"].font = Font(italic=True, size=8, color="555555")
    ws[f"A{row_num}"].fill = GREEN_LIGHT

    ws.freeze_panes = "A4"

    buf = io.BytesIO()
    wb.save(buf); buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"Lista_Refacciones_{date.today()}.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.route('/api/refacciones/export/pdf', methods=['GET'])
def export_refacciones_pdf():
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
    from datetime import date

    rows = sb.select('refacciones', select='*', order='seccion.asc,nombre.asc')

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=8*mm, rightMargin=8*mm,
                            topMargin=8*mm, bottomMargin=8*mm)

    GREEN_DARK  = colors.HexColor('#1F5C2E')
    GREEN_MED   = colors.HexColor('#2E7D32')
    GREEN_LIGHT = colors.HexColor('#C8E6C9')
    RED   = colors.HexColor('#C62828')
    ORG   = colors.HexColor('#E65100')
    GRAY  = colors.HexColor('#F5F5F5')
    WHITE = colors.white

    def ps(size=7, bold=False, color=colors.black, align=TA_LEFT):
        return ParagraphStyle('x', fontSize=size, leading=size+2,
                              fontName='Helvetica-Bold' if bold else 'Helvetica',
                              textColor=color, alignment=align)

    crit_col = {'ALTA': RED, 'MEDIA': ORG, 'BAJA': GREEN_MED}
    CW = [7*mm,55*mm,30*mm,18*mm,16*mm,10*mm,10*mm,14*mm,24*mm,24*mm,14*mm,30*mm]

    sections = {}
    for r in rows:
        sections.setdefault(r['seccion'] or 'Sin seccion', []).append(r)

    story = []

    # ---- Titulo ----
    t = Table([[Paragraph('LISTA DE REFACCIONES — ALMACÉN MANTENIMIENTO | AD-PACK Termoformado',
                          ps(12, True, WHITE, TA_CENTER))]],
              colWidths=[sum(CW)])
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_DARK),
                           ('TOPPADDING',(0,0),(-1,-1),5),('BOTTOMPADDING',(0,0),(-1,-1),5)]))
    story.append(t)

    s = Table([[f'Área: Mantenimiento / Termoformado',
                'Responsable: _________________',
                'Revisión: 00',
                f'Fecha: {date.today()}']],
              colWidths=[sum(CW)*0.32, sum(CW)*0.32, sum(CW)*0.16, sum(CW)*0.20])
    s.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_MED),
                           ('TEXTCOLOR',(0,0),(-1,-1),WHITE),
                           ('FONTSIZE',(0,0),(-1,-1),7.5),
                           ('FONTNAME',(0,0),(-1,-1),'Helvetica-Bold'),
                           ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(s)
    story.append(Spacer(1,2*mm))

    num = 1
    HDRS = ['#','REFACCIÓN / DESCRIPCIÓN','MARCA / MODELO','CATEGORÍA','CRITICIDAD',
            'CANT.\nMÍN.','STOCK\nACT.','T. ENTREGA','PROVEEDOR SUGERIDO','UBICACIÓN\nALMACÉN',
            'COSTO\nAPROX $','NOTAS']

    for sec, items in sections.items():
        sh = Table([[Paragraph(f'  ▌ {sec.upper()}', ps(8, True, WHITE))]], colWidths=[sum(CW)])
        sh.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_MED),
                                ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
        story.append(sh)

        tdata = [[Paragraph(h, ps(7,True,WHITE,TA_CENTER)) for h in HDRS]]
        tstyle = [
            ('BACKGROUND',(0,0),(-1,0),GREEN_MED),
            ('GRID',(0,0),(-1,-1),0.3,colors.HexColor('#BDBDBD')),
            ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
            ('TOPPADDING',(0,0),(-1,-1),2),('BOTTOMPADDING',(0,0),(-1,-1),2),
        ]

        for i, r in enumerate(items, 1):
            low = r['stock_actual'] <= r['cant_min']
            cc  = crit_col.get(r['criticidad'] or 'MEDIA', ORG)
            bg  = GRAY if i % 2 == 0 else WHITE
            marca_modelo = ' / '.join([x for x in [r['marca'] or '', r['modelo'] or ''] if x])
            costo_txt = f"${r['costo']:,.0f}" if r['costo'] else ''
            tdata.append([
                Paragraph(str(num),           ps(7,align=TA_CENTER)),
                Paragraph(str(r['nombre'] or ''),     ps(7)),
                Paragraph(marca_modelo,               ps(7)),
                Paragraph(str(r['categoria'] or ''),  ps(7)),
                Paragraph(str(r['criticidad'] or ''), ps(7,True,WHITE,TA_CENTER)),
                Paragraph(str(r['cant_min']),          ps(7,align=TA_CENTER)),
                Paragraph(str(r['stock_actual']),      ps(7,bold=low,color=RED if low else colors.black,align=TA_CENTER)),
                Paragraph(str(r['tiempo_entrega'] or ''), ps(7)),
                Paragraph(str(r['proveedor'] or ''),   ps(7)),
                Paragraph(str(r['ubicacion'] or ''),   ps(7)),
                Paragraph(costo_txt,                   ps(7,align=TA_RIGHT)),
                Paragraph(str(r['notas'] or ''),       ps(7)),
            ])
            tstyle += [('BACKGROUND',(0,i),(-1,i),bg),
                       ('BACKGROUND',(4,i),(4,i),cc)]
            num += 1

        dt = Table(tdata, colWidths=CW, repeatRows=1)
        dt.setStyle(TableStyle(tstyle))
        story.append(dt)
        story.append(Spacer(1,2*mm))

    # Footer
    ft = Table([[Paragraph('🔴 ALTA = Paro de producción    |    🟡 MEDIA = Afecta eficiencia    |    🟢 BAJA = Preventivo    |    ✓ = Identificado en almacén',
                            ps(6, color=colors.HexColor('#555555')))]],
               colWidths=[sum(CW)])
    ft.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_LIGHT),
                            ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(ft)
    story.append(Spacer(1,6*mm))

    firma = Table([['Elaboró:', '', '', '', 'Revisó:', '', '', '', 'Autorizó:', '', '', '']],
                  colWidths=[sum(CW)/12]*12)
    firma.setStyle(TableStyle([
        ('FONTSIZE',(0,0),(-1,-1),8),
        ('FONTNAME',(0,0),(-1,-1),'Helvetica-Bold'),
        ('LINEBELOW',(1,0),(3,0),0.5,colors.grey),
        ('LINEBELOW',(5,0),(7,0),0.5,colors.grey),
        ('LINEBELOW',(9,0),(11,0),0.5,colors.grey),
    ]))
    story.append(firma)

    doc.build(story)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"Lista_Refacciones_{date.today()}.pdf",
                     mimetype='application/pdf')

@app.route('/api/refacciones/export/pdf-a9f2', methods=['GET'])
def export_refacciones_pdf_a9f2():
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image as RLImage
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from datetime import date

    rows = sb.select('refacciones', select='*', order='seccion.asc,nombre.asc')

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=8*mm, rightMargin=8*mm,
                            topMargin=8*mm, bottomMargin=8*mm)

    GREEN_DARK  = colors.HexColor('#1F5C2E')
    GREEN_MED   = colors.HexColor('#2E7D32')
    GREEN_LIGHT = colors.HexColor('#C8E6C9')
    RED   = colors.HexColor('#C62828')
    ORG   = colors.HexColor('#E65100')
    GRAY  = colors.HexColor('#F5F5F5')
    WHITE = colors.white

    def ps(size=6.5, bold=False, color=colors.black, align=TA_LEFT):
        return ParagraphStyle('x', fontSize=size, leading=size+2,
                              fontName='Helvetica-Bold' if bold else 'Helvetica',
                              textColor=color, alignment=align)

    # Formato oficial A9-F2 "REFACCIONES" Rev.01
    CW = [8*mm,10*mm,44*mm,26*mm,22*mm,14*mm,12*mm,12*mm,16*mm,16*mm,18*mm,26*mm,18*mm]
    HDRS = ['ITEM','(N) NORMAL\n(C) CRÍTICA','DESCRIPCIÓN','NÚMERO DE PARTE\n/ MODELO','UBICACIÓN',
            'STATUS','MÁXIMO','MÍNIMO','PUNTO DE\nREORDEN','INVENTARIO\nREAL',
            'TIEMPO DE ENTREGA\nDEL PROVEEDOR','EQUIPOS A LOS\nQUE PERTENECE','IMAGEN']

    def get_imagen_flowable(r):
        """Intenta obtener la imagen de la refaccion (foto subida o URL) como
        thumbnail para la tabla. Si falla o no hay imagen, regresa celda vacia."""
        try:
            raw = None
            if r['foto_b64']:
                raw = base64.b64decode(r['foto_b64'])
            elif r['imagen_url']:
                resp = _requests.get(r['imagen_url'], timeout=4)
                if resp.status_code == 200:
                    raw = resp.content
            if raw:
                img = RLImage(io.BytesIO(raw), width=15*mm, height=15*mm)
                img.hAlign = 'CENTER'
                return img
        except Exception:
            pass
        return ''

    def status_de(r):
        if r['stock_actual'] <= 0:
            return 'AGOTADO', RED
        if r['stock_actual'] <= r['cant_min']:
            return 'BAJO', ORG
        return 'OK', GREEN_MED

    sections = {}
    for r in rows:
        sections.setdefault(r['seccion'] or 'Sin seccion', []).append(r)

    story = []

    # ---- Titulo (formato A9-F2) ----
    t = Table([[Paragraph('LISTA DE REFACCIONES — AD-PACK  |  Formato A9-F2 Rev.01',
                          ps(12, True, WHITE, TA_CENTER))]],
              colWidths=[sum(CW)])
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_DARK),
                           ('TOPPADDING',(0,0),(-1,-1),5),('BOTTOMPADDING',(0,0),(-1,-1),5)]))
    story.append(t)

    s = Table([[f'Área: Mantenimiento / Termoformado',
                'Responsable: _________________',
                'Revisión: 01',
                f'Fecha: {date.today()}']],
              colWidths=[sum(CW)*0.32, sum(CW)*0.32, sum(CW)*0.16, sum(CW)*0.20])
    s.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_MED),
                           ('TEXTCOLOR',(0,0),(-1,-1),WHITE),
                           ('FONTSIZE',(0,0),(-1,-1),7.5),
                           ('FONTNAME',(0,0),(-1,-1),'Helvetica-Bold'),
                           ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(s)
    story.append(Spacer(1,2*mm))

    num = 1
    for sec, items in sections.items():
        sh = Table([[Paragraph(f'  ▌ {sec.upper()}', ps(8, True, WHITE))]], colWidths=[sum(CW)])
        sh.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_MED),
                                ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
        story.append(sh)

        tdata = [[Paragraph(h, ps(6.5,True,WHITE,TA_CENTER)) for h in HDRS]]
        tstyle = [
            ('BACKGROUND',(0,0),(-1,0),GREEN_MED),
            ('GRID',(0,0),(-1,-1),0.3,colors.HexColor('#BDBDBD')),
            ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
            ('TOPPADDING',(0,0),(-1,-1),2),('BOTTOMPADDING',(0,0),(-1,-1),2),
        ]

        for i, r in enumerate(items, 1):
            bg = GRAY if i % 2 == 0 else WHITE
            nc = 'C' if (r['criticidad'] or 'MEDIA') == 'ALTA' else 'N'
            nc_color = RED if nc == 'C' else GREEN_MED
            num_parte_modelo = r['numero_parte'] or r['modelo'] or ''
            status_txt, status_color = status_de(r)
            tdata.append([
                Paragraph(str(num),                    ps(align=TA_CENTER)),
                Paragraph(nc,                           ps(6.5,True,nc_color,TA_CENTER)),
                Paragraph(str(r['nombre'] or ''),       ps()),
                Paragraph(str(num_parte_modelo),        ps()),
                Paragraph(str(r['ubicacion'] or ''),    ps()),
                Paragraph(status_txt,                   ps(6.5,True,status_color,TA_CENTER)),
                Paragraph('',                           ps(align=TA_CENTER)),  # MAXIMO: no se rastrea aun
                Paragraph(str(r['cant_min']),           ps(align=TA_CENTER)),
                Paragraph('',                           ps(align=TA_CENTER)),  # PUNTO DE REORDEN: no se rastrea aun
                Paragraph(str(r['stock_actual']),       ps(6.5,True, RED if status_txt!='OK' else colors.black, TA_CENTER)),
                Paragraph(str(r['tiempo_entrega'] or ''), ps()),
                Paragraph(str(r['seccion'] or ''),      ps()),
                get_imagen_flowable(r),
            ])
            tstyle += [('BACKGROUND',(0,i),(-1,i),bg)]
            num += 1

        dt = Table(tdata, colWidths=CW, repeatRows=1)
        dt.setStyle(TableStyle(tstyle))
        story.append(dt)
        story.append(Spacer(1,2*mm))

    # Footer
    ft = Table([[Paragraph('(N) Normal  |  (C) Crítica  |  STATUS: OK = stock suficiente, BAJO = por debajo del mínimo, AGOTADO = sin existencia  |  MÁXIMO y PUNTO DE REORDEN: pendientes de definir',
                            ps(6, color=colors.HexColor('#555555')))]],
               colWidths=[sum(CW)])
    ft.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),GREEN_LIGHT),
                            ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(ft)
    story.append(Spacer(1,6*mm))

    firma = Table([['Elaboró:', '', '', '', 'Revisó:', '', '', '', 'Autorizó:', '', '', '', '']],
                  colWidths=[sum(CW)/13]*13)
    firma.setStyle(TableStyle([
        ('FONTSIZE',(0,0),(-1,-1),8),
        ('FONTNAME',(0,0),(-1,-1),'Helvetica-Bold'),
        ('LINEBELOW',(1,0),(3,0),0.5,colors.grey),
        ('LINEBELOW',(5,0),(7,0),0.5,colors.grey),
        ('LINEBELOW',(9,0),(11,0),0.5,colors.grey),
    ]))
    story.append(firma)

    doc.build(story)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"A9-F2_Refacciones_{date.today()}.pdf",
                     mimetype='application/pdf')

@app.route('/api/refacciones/export/pdf-pedido', methods=['GET'])
def export_refacciones_pdf_pedido():
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from datetime import date

    todas = sb.select('refacciones', select='*', order='proveedor.asc,nombre.asc')
    rows = [r for r in todas if (r.get('stock_actual') or 0) < (r.get('cant_min') or 0)]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=8*mm, rightMargin=8*mm,
                            topMargin=8*mm, bottomMargin=8*mm)

    RED_DARK  = colors.HexColor('#B71C1C')
    RED_MED   = colors.HexColor('#C62828')
    RED_LIGHT = colors.HexColor('#FFCDD2')
    ORG   = colors.HexColor('#E65100')
    GREEN_MED = colors.HexColor('#2E7D32')
    GRAY  = colors.HexColor('#F5F5F5')
    WHITE = colors.white

    def ps(size=7, bold=False, color=colors.black, align=TA_LEFT):
        return ParagraphStyle('x', fontSize=size, leading=size+2,
                              fontName='Helvetica-Bold' if bold else 'Helvetica',
                              textColor=color, alignment=align)

    crit_col = {'ALTA': RED_MED, 'MEDIA': ORG, 'BAJA': GREEN_MED}
    CW = [7*mm,70*mm,25*mm,20*mm,16*mm,16*mm,16*mm,20*mm,24*mm,34*mm]

    grupos = {}
    for r in rows:
        grupos.setdefault(r['proveedor'] or 'Sin proveedor asignado', []).append(r)

    story = []
    t = Table([[Paragraph('LISTA DE REFACCIONES A PEDIR — STOCK POR DEBAJO DEL MÍNIMO | AD-PACK',
                          ps(12, True, WHITE, TA_CENTER))]], colWidths=[sum(CW)])
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),RED_DARK),
                           ('TOPPADDING',(0,0),(-1,-1),5),('BOTTOMPADDING',(0,0),(-1,-1),5)]))
    story.append(t)

    s = Table([[f'Total de refacciones a pedir: {len(rows)}',
                'Solicitado por: _________________',
                f'Fecha: {date.today()}']],
              colWidths=[sum(CW)//3, sum(CW)//3, sum(CW)-2*(sum(CW)//3)])
    s.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),RED_MED),
                           ('TEXTCOLOR',(0,0),(-1,-1),WHITE),
                           ('FONTSIZE',(0,0),(-1,-1),7.5),
                           ('FONTNAME',(0,0),(-1,-1),'Helvetica-Bold'),
                           ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(s)
    story.append(Spacer(1,2*mm))

    if not rows:
        story.append(Paragraph('✅ No hay refacciones por debajo del stock mínimo en este momento.', ps(10, True, GREEN_MED)))
    num = 1
    HDRS = ['#','REFACCION / DESCRIPCION','MARCA','MODELO','CRITICIDAD','MIN','STOCK','A PEDIR','ENTREGA','UBICACION']

    for prov, items in grupos.items():
        sh = Table([[Paragraph(f'  🛒 PROVEEDOR: {prov.upper()}', ps(8, True, WHITE))]], colWidths=[sum(CW)])
        sh.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),RED_MED),
                                ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
        story.append(sh)

        tdata = [[Paragraph(h, ps(7,True,WHITE,TA_CENTER)) for h in HDRS]]
        tstyle = [
            ('BACKGROUND',(0,0),(-1,0),RED_MED),
            ('GRID',(0,0),(-1,-1),0.3,colors.HexColor('#BDBDBD')),
            ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
            ('TOPPADDING',(0,0),(-1,-1),2),('BOTTOMPADDING',(0,0),(-1,-1),2),
        ]
        for i, r in enumerate(items, 1):
            cc = crit_col.get(r['criticidad'] or 'MEDIA', ORG)
            bg = GRAY if i % 2 == 0 else WHITE
            a_pedir = max(1, r['cant_min'] - r['stock_actual'])
            tdata.append([
                Paragraph(str(num),                    ps(7,align=TA_CENTER)),
                Paragraph(str(r['nombre'] or ''),       ps(7)),
                Paragraph(str(r['marca'] or ''),        ps(7)),
                Paragraph(str(r['modelo'] or ''),       ps(7)),
                Paragraph(str(r['criticidad'] or ''),   ps(7,True,WHITE,TA_CENTER)),
                Paragraph(str(r['cant_min']),           ps(7,align=TA_CENTER)),
                Paragraph(str(r['stock_actual']),       ps(7,True,RED_MED,TA_CENTER)),
                Paragraph(str(a_pedir),                 ps(8,True,RED_DARK,TA_CENTER)),
                Paragraph(str(r['tiempo_entrega'] or ''), ps(7)),
                Paragraph(str(r['ubicacion'] or ''),    ps(7)),
            ])
            tstyle += [('BACKGROUND',(0,i),(-1,i),bg),
                       ('BACKGROUND',(4,i),(4,i),cc)]
            num += 1

        dt = Table(tdata, colWidths=CW, repeatRows=1)
        dt.setStyle(TableStyle(tstyle))
        story.append(dt)
        story.append(Spacer(1,2*mm))

    ft = Table([[Paragraph('"A PEDIR" = Cant. Mínima − Stock Actual (mínimo 1)  |  🔴 ALTA = Paro de producción  |  🟡 MEDIA  |  🟢 BAJA',
                            ps(6, color=colors.HexColor('#555555')))]], colWidths=[sum(CW)])
    ft.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),RED_LIGHT),
                            ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(ft)

    doc.build(story)
    buf.seek(0)
    return send_file(buf, as_attachment=True,
                     download_name=f"Lista_Para_Pedir_{date.today()}.pdf",
                     mimetype='application/pdf')



@app.route("/imprimir", methods=["POST"])
def imprimir_proxy():
    """Proxy: reenvía peticiones de la PWA a la Pi (100.87.53.113:5000)"""
    try:
        body = request.get_json(silent=True)
        response = requests.post(
            "https://100.87.53.113:5000/imprimir",
            json=body,
            verify=False,
            timeout=10
        )
        return response.json(), response.status_code
    except Exception as e:
        return jsonify({"ok": False, "error": f"No se pudo conectar con la impresora: {str(e)}"}), 500

# ══════════════════════════════════════════════════════════
#  TRAZABILIDAD DE PRODUCCION  (datos del colector MQTT/Dingtian)
# ══════════════════════════════════════════════════════════
from datetime import timedelta as _timedelta, timezone as _tz

TRAZA_TZ = _tz(_timedelta(hours=-6))   # hora local de planta (Mexico, UTC-6)


def _traza_rango_dia(fecha_str):
    """(inicio_utc_iso, fin_utc_iso) para el dia local dado 'YYYY-MM-DD'."""
    y, m, d = [int(x) for x in fecha_str.split('-')]
    ini_local = datetime.datetime(y, m, d, 0, 0, 0, tzinfo=TRAZA_TZ)
    fin_local = ini_local + _timedelta(days=1)
    return (ini_local.astimezone(_tz.utc).isoformat(),
            fin_local.astimezone(_tz.utc).isoformat())


@app.route('/trazabilidad')
@app.route('/trazabilidad.html')
def trazabilidad_page():
    html = open('trazabilidad.html', encoding='utf-8').read()
    return html, 200, {'Content-Type': 'text/html; charset=utf-8',
                       'Cache-Control': 'no-store'}


@app.route('/api/traza/maquinas', methods=['GET'])
def traza_maquinas():
    return jsonify(sb.select('maquinas', select='*', order='id.asc'))

@app.route('/api/traza/maquinas', methods=['POST'])
def traza_maquinas_guardar():
    d = request.json or {}
    if not d.get('id') or not d.get('nombre'):
        return jsonify({'error': 'id y nombre son requeridos'}), 400
    sb.insert('maquinas', {
        'id': d['id'], 'nombre': d['nombre'],
        'dingtian_sn': str(d.get('dingtian_sn', '')),
        'entrada_ciclo': d.get('entrada_ciclo'),
        'entrada_marcha': d.get('entrada_marcha'),
        'estado_activo': d.get('estado_activo', 'ON'),
        'paro_gap_seg': d.get('paro_gap_seg', 25),
    }, upsert=True, on_conflict='id', return_rows=False)
    return jsonify({'ok': True})


@app.route('/api/traza/resumen', methods=['GET'])
def traza_resumen():
    maquina = request.args.get('maquina', '')
    fecha   = request.args.get('fecha') or datetime.datetime.now(TRAZA_TZ).strftime('%Y-%m-%d')
    if not maquina:
        return jsonify({'error': 'falta maquina'}), 400
    ini, fin = _traza_rango_dia(fecha)

    # 'corte de conteo': si un supervisor firmo un reset hoy, los contadores
    # (piezas, NG, grafica, ultima pieza) se cuentan desde ese momento.
    cortes = sb.select('cortes_conteo', select='ts,firmo_nombre',
                       maquina='eq.' + maquina, ts='gte.' + ini,
                       order='ts.desc', limit=1)
    cortes = [c for c in cortes if c['ts'] < fin]
    desde = cortes[0]['ts'] if cortes else ini
    ultimo_corte = cortes[0] if cortes else None

    # PostgREST via el cliente SB solo acepta 1 filtro por campo (kwargs),
    # asi que traemos desde 'desde' y recortamos 'fin' en python.
    prod = sb.select('produccion', select='minuto,piezas',
                     maquina='eq.' + maquina, minuto='gte.' + desde)
    prod = [p for p in prod if p['minuto'] < fin]

    # los paros SI se muestran del dia completo (el corte es solo del conteo)
    paros = sb.select('paros', select='*',
                      maquina='eq.' + maquina,
                      inicio='gte.' + ini, order='inicio.desc')
    paros = [p for p in paros if p['inicio'] < fin]

    ordenes = sb.select('v_produccion_por_orden', select='*',
                        maquina='eq.' + maquina, order='inicio.desc', limit=30)

    # solo las ultimas piezas para mostrar hora exacta (ligero para polling 1s)
    pulsos = sb.select('pulsos', select='ts',
                       maquina='eq.' + maquina, ts='gte.' + desde,
                       order='ts.desc', limit=20)

    ng_rows = sb.select('piezas_ng', select='ts',
                        maquina='eq.' + maquina, ts='gte.' + desde)
    ng_hoy = len([n for n in ng_rows if n['ts'] < fin])

    por_hora = [0] * 24
    total = 0
    for p in prod:
        h = datetime.datetime.fromisoformat(p['minuto']).astimezone(TRAZA_TZ).hour
        por_hora[h] += p['piezas']
        total += p['piezas']

    ultima = pulsos[0]['ts'] if pulsos else None

    ahora = datetime.datetime.now(_tz.utc)
    paro_seg = 0
    for p in paros:
        if p.get('fin'):
            paro_seg += p.get('duracion_seg') or 0
        else:
            ini_p = datetime.datetime.fromisoformat(p['inicio'])
            paro_seg += int((ahora - ini_p).total_seconds())

    return jsonify({
        'maquina': maquina,
        'fecha': fecha,
        'piezas_hoy': total,
        'ng_hoy': ng_hoy,
        'scrap_pct': round(100 * ng_hoy / (total + ng_hoy), 1) if (total + ng_hoy) else 0,
        'paros_hoy': len(paros),
        'tiempo_paro_min': round(paro_seg / 60),
        'ultima_pieza': ultima,
        'por_hora': por_hora,
        'ultimo_corte': ultimo_corte,
        'paros': paros,
        'ordenes': ordenes,
        'pulsos_recientes': [p['ts'] for p in pulsos],
    })


@app.route('/api/traza/ordenes', methods=['POST'])
def traza_crear_orden():
    d = request.json or {}
    if not d.get('maquina') or not d.get('orden'):
        return jsonify({'error': 'maquina y orden requeridos'}), 400
    # cierra cualquier orden abierta de esa maquina
    abiertas = sb.select('ordenes', select='id',
                         maquina='eq.' + d['maquina'], fin='is.null')
    for o in abiertas:
        sb.update('ordenes', {'fin': datetime.datetime.now(_tz.utc).isoformat()},
                  return_rows=False, id='eq.' + str(o['id']))
    nueva = sb.insert('ordenes', {
        'maquina': d['maquina'], 'orden': d['orden'],
        'lote_material': d.get('lote_material', ''), 'molde': d.get('molde', ''),
        'operador': d.get('operador', ''), 'turno': d.get('turno') or None,
    })
    return jsonify({'ok': True, 'id': nueva[0]['id']})


@app.route('/api/traza/ordenes/<int:oid>/cerrar', methods=['POST'])
def traza_cerrar_orden(oid):
    sb.update('ordenes', {'fin': datetime.datetime.now(_tz.utc).isoformat()},
              return_rows=False, id='eq.' + str(oid))
    return jsonify({'ok': True})


@app.route('/api/traza/paros/<int:pid>/motivo', methods=['POST'])
def traza_motivo_paro(pid):
    d = request.json or {}
    sb.update('paros', {'motivo': d.get('motivo', '')},
              return_rows=False, id='eq.' + str(pid))
    return jsonify({'ok': True})


@app.route('/api/traza/ng', methods=['POST'])
def traza_ng():
    """Registra 1 pieza NG (boton '+1 NG'). La liga a la orden abierta si hay."""
    d = request.json or {}
    maquina = d.get('maquina', '')
    if not maquina:
        return jsonify({'error': 'falta maquina'}), 400
    abiertas = sb.select('ordenes', select='id',
                         maquina='eq.' + maquina, fin='is.null')
    fila = sb.insert('piezas_ng', {
        'maquina': maquina,
        'orden_id': abiertas[0]['id'] if abiertas else None,
    })
    return jsonify({'ok': True, 'id': fila[0]['id']})


@app.route('/api/traza/corte', methods=['POST'])
def traza_corte():
    """Resetea el conteo del dashboard (no borra datos). Requiere firma admin."""
    d = request.json or {}
    maquina = d.get('maquina', '')
    email = (d.get('email') or '').strip().lower()
    pin = (d.get('pin') or '').strip()
    if not maquina:
        return jsonify({'error': 'falta maquina'}), 400
    rows = sb.select('users', select='nombre,email,rol',
                     email='eq.' + email, pin_hash='eq.' + hash_pin(pin))
    if not rows:
        return jsonify({'error': 'Correo o PIN incorrecto'}), 401
    u = rows[0]
    if (u.get('rol') or '') != 'admin':
        return jsonify({'error': 'Solo un supervisor/admin puede firmar el corte'}), 403
    sb.insert('cortes_conteo', {
        'maquina': maquina,
        'firmo_nombre': u['nombre'], 'firmo_email': u['email'],
    }, return_rows=False)
    return jsonify({'ok': True, 'firmo': u['nombre']})


@app.route('/api/traza/ng/ultimo', methods=['DELETE'])
def traza_ng_undo():
    """Borra la ultima pieza NG capturada de esa maquina (deshacer)."""
    maquina = request.args.get('maquina', '')
    if not maquina:
        return jsonify({'error': 'falta maquina'}), 400
    ult = sb.select('piezas_ng', select='id',
                    maquina='eq.' + maquina, order='ts.desc', limit=1)
    if not ult:
        return jsonify({'ok': True, 'borrado': 0})
    sb.delete('piezas_ng', return_rows=False, id='eq.' + str(ult[0]['id']))
    return jsonify({'ok': True, 'borrado': 1})


@app.route('/banos')
@app.route('/banos.html')
def banos_page():
    html = open('banos.html', encoding='utf-8').read()
    return html, 200, {'Content-Type': 'text/html; charset=utf-8',
                       'Cache-Control': 'no-store'}

@app.route('/api/banos/personal', methods=['GET'])
def banos_personal():
    rows = sb.select('banos_personal', select='nombre', order='nombre.asc')
    return jsonify([r['nombre'] for r in rows])

@app.route('/api/banos/estado', methods=['GET'])
def banos_estado():
    """Quien esta actualmente adentro (sin salida registrada)."""
    rows = sb.select('banos_registro', select='id,nombre,lugar,entrada',
                      salida='is.null', order='entrada.asc')
    return jsonify(rows)

@app.route('/api/banos/historial', methods=['GET'])
def banos_historial():
    fecha = request.args.get('fecha') or datetime.datetime.now(TRAZA_TZ).strftime('%Y-%m-%d')
    desde, hasta = _traza_rango_dia(fecha)
    rows = sb.select('banos_registro', select='id,nombre,lugar,entrada,salida',
                      entrada='gte.' + desde, order='entrada.desc', limit=200)
    rows = [r for r in rows if r['entrada'] < hasta]
    return jsonify(rows)

@app.route('/api/banos/entrada', methods=['POST'])
def banos_entrada():
    d = request.json or {}
    nombre = (d.get('nombre') or '').strip()
    lugar = (d.get('lugar') or 'General').strip() or 'General'
    if not nombre:
        return jsonify({'error': 'Falta el nombre'}), 400
    abierto = sb.select('banos_registro', select='id', nombre='eq.' + nombre, salida='is.null')
    if abierto:
        return jsonify({'error': f'{nombre} ya tiene una entrada sin registrar salida'}), 409
    try:
        row = sb.insert('banos_registro', {'nombre': nombre, 'lugar': lugar})
        return jsonify({'ok': True, 'registro': row[0] if row else None})
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 409:
            return jsonify({'error': f'{nombre} ya tiene una entrada sin registrar salida'}), 409
        return jsonify({'error': str(e)}), 500

@app.route('/api/banos/salida', methods=['POST'])
def banos_salida():
    d = request.json or {}
    nombre = (d.get('nombre') or '').strip()
    if not nombre:
        return jsonify({'error': 'Falta el nombre'}), 400
    abierto = sb.select('banos_registro', select='id', nombre='eq.' + nombre, salida='is.null')
    if not abierto:
        return jsonify({'error': f'{nombre} no tiene una entrada abierta'}), 404
    row = sb.update('banos_registro', {'salida': datetime.datetime.now(_tz.utc).isoformat()},
                     id='eq.' + str(abierto[0]['id']))
    return jsonify({'ok': True, 'registro': row[0] if row else None})


# ===================== CHECADOR HIKVISION (asistencia) =====================
# Cada checador Hikvision DS-K1T343 empuja sus checadas por HTTP Listening:
#   planta Matriz     -> POST /checador            (o /checador/matriz)
#   planta Conversion -> POST /checador/conversion
# Se guardan en la tabla 'checadas' (Supabase) con su planta y se consultan en
# la pagina /asistencia.

_CK_PLANTAS = {'matriz': 'Matriz', 'conversion': 'Conversión'}

_CK_METODO = {75: 'Cara', 76: 'Huella', 1: 'Tarjeta', 8: 'Tarjeta',
              38: 'Cara', 10: 'Huella'}
_CK_TIPO = {'checkIn': 'Entrada', 'checkOut': 'Salida',
            'breakOut': 'Salida descanso', 'breakIn': 'Regreso descanso',
            'overtimeIn': 'Entrada extra', 'overtimeOut': 'Salida extra'}


def _ck_extraer(payload):
    # El JSON puede venir envuelto ({...,"AccessControllerEvent":{...}}) o ser
    # directamente el evento interno (con majorEventType en la raiz).
    ace = payload.get('AccessControllerEvent')
    if ace is None and 'majorEventType' in payload:
        ace = payload
    ace = ace or {}
    if ace.get('majorEventType') != 5:
        return None
    empleado = str(ace.get('employeeNoString') or ace.get('employeeNo') or '').strip()
    nombre = (ace.get('name') or '').strip()
    if not empleado and not nombre:
        return None
    sub = ace.get('subEventType')
    estado = ace.get('attendanceStatus') or ''
    return {
        'fecha_hora': (payload.get('dateTime') or ace.get('time')
                       or ace.get('dateTime') or None),
        'empleado_no': empleado,
        'nombre': nombre or '(sin nombre)',
        'tipo': _CK_TIPO.get(estado, estado or 's.d.'),
        'metodo': _CK_METODO.get(sub, f'otro ({sub})' if sub is not None else 's.d.'),
        'serial_no': ace.get('serialNo'),
        'raw': payload,
    }


def _ck_payload():
    # Hikvision manda el JSON del evento en un campo del multipart. El nombre
    # del campo cambia por firmware: event_log, AccessControllerEvent, etc.
    for key in ('event_log', 'AccessControllerEvent', 'EventNotificationAlert',
                'access_event'):
        if key in request.form:
            try:
                return json.loads(request.form[key])
            except Exception:
                pass
        if key in request.files:
            try:
                return json.loads(request.files[key].read().decode('utf-8', 'ignore'))
            except Exception:
                pass
    # Cualquier otro campo del form que parsee como JSON
    for v in request.form.values():
        v = (v or '').strip()
        if v.startswith('{'):
            try:
                d = json.loads(v)
                if isinstance(d, dict):
                    return d
            except Exception:
                pass
    # Cuerpo crudo (por si viene JSON directo)
    data = (request.get_data(as_text=True) or '').strip()
    if data.startswith('{'):
        try:
            return json.loads(data)
        except Exception:
            pass
    return None


def _ck_guardar(fila):
    try:
        sb.insert('checadas', fila, upsert=True,
                  on_conflict='empleado_no,fecha_hora,serial_no', return_rows=False)
    except Exception as e:
        # Si la tabla aun no tiene la columna 'planta' (falta correr
        # schema_checadas_planta.sql), guarda sin ella para no perder la checada.
        if 'planta' not in fila:
            raise
        print(f'[checador] reintento sin planta: {e}')
        fila = {k: v for k, v in fila.items() if k != 'planta'}
        sb.insert('checadas', fila, upsert=True,
                  on_conflict='empleado_no,fecha_hora,serial_no', return_rows=False)


@app.route('/checador', methods=['GET', 'POST'])
@app.route('/checador/<planta>', methods=['GET', 'POST'])
def checador_recibir(planta='matriz'):
    planta = planta.lower()
    nombre_planta = _CK_PLANTAS.get(planta, planta.capitalize())
    if request.method == 'GET':
        return f'checador endpoint vivo ({nombre_planta})', 200
    payload = _ck_payload()
    if payload:
        ev = _ck_extraer(payload)
        if ev is not None:
            ev['planta'] = nombre_planta
            # Guarda el ultimo evento con persona, para diagnostico (ver /checador/ultimo)
            try:
                with open(f'/tmp/checador_ultimo_{planta}.json', 'w') as _fp:
                    json.dump(payload, _fp, ensure_ascii=False)
            except Exception:
                pass
            try:
                _ck_guardar(ev)
            except Exception as e:
                print(f'[checador {planta}] error guardando: {e}')
    # Siempre 200: si respondemos error el aparato reintenta y traba la cola.
    return 'OK', 200


# ─── Checador movil: Ingenieria checa desde el celular ───────────────────
# Solo usuarios con permiso 'checador' (o admin). Cada checada pide ubicacion
# GPS y una selfie; se guarda en la misma tabla 'checadas' con metodo 'Móvil'
# para que salga en Asistencia. Las plantas (geocercas) viven en ajustes
# 'checador_movil_plantas' = [{nombre, lat, lng, radio_m}].

def _cm_usuario(email):
    email = (email or '').strip().lower()
    if not email:
        return None
    rows = sb.select('users', select='nombre,email,rol,permisos', email='eq.' + email)
    if not rows:
        return None
    u = rows[0]
    permisos = [p.strip() for p in (u.get('permisos') or '').split(',')]
    if u.get('rol') == 'admin' or u.get('permisos') == 'all' or 'checador' in permisos:
        return u
    return None


def _cm_plantas():
    try:
        rows = sb.select('ajustes', select='valor', clave='eq.checador_movil_plantas')
        return json.loads(rows[0]['valor']) if rows and rows[0].get('valor') else []
    except Exception:
        return []


def _cm_distancia_m(lat1, lng1, lat2, lng2):
    import math
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _cm_ubicar(lat, lng):
    """(planta, distancia_m) de la geocerca donde esta; ('Fuera de planta', dist a la mas cercana) si ninguna."""
    mejor = None
    for pl in _cm_plantas():
        d = _cm_distancia_m(lat, lng, float(pl['lat']), float(pl['lng']))
        if mejor is None or d < mejor[1]:
            mejor = (pl, d)
    if mejor and mejor[1] <= float(mejor[0].get('radio_m') or 200):
        return mejor[0]['nombre'], round(mejor[1])
    return 'Fuera de planta', (round(mejor[1]) if mejor else None)


def _cm_habilitados():
    """Usuarios con permiso 'checador' explicito (los que tienen checador movil).
    En asistencia su numero de empleado es su correo."""
    try:
        rows = sb.select('users', select='nombre,email,permisos', permisos='ilike.*checador*')
    except Exception:
        return []
    out = []
    vinc = _ck_vinculos()
    for u in rows:
        permisos = [p.strip() for p in (u.get('permisos') or '').split(',')]
        correo = (u.get('email') or '').strip().lower()
        if correo and 'checador' in permisos:
            out.append({'empleado_no': vinc.get(correo, correo), 'usuario_movil': correo,
                        'nombre': u.get('nombre') or correo})
    return out


def _ck_vinculos():
    """{usuario: empleado_no} de las personas que checan en el celular y tambien
    en un checador fisico. Asi sus checadas se juntan en una sola persona."""
    try:
        rows = sb.select('ajustes', select='valor', clave='eq.checador_vinculos')
        d = json.loads(rows[0]['valor']) if rows and rows[0].get('valor') else {}
        return {str(k).strip().lower(): str(v).strip() for k, v in d.items() if str(v).strip()}
    except Exception:
        return {}


def _ck_unificar(rows, vinc=None):
    """Cambia el usuario de las checadas moviles por el numero del checador vinculado."""
    vinc = _ck_vinculos() if vinc is None else vinc
    if vinc:
        for r in rows:
            no = vinc.get(str(r.get('empleado_no') or '').strip().lower())
            if no:
                r['usuario_movil'] = r['empleado_no']
                r['empleado_no'] = no
    return rows


def _cm_es_admin(u):
    return bool(u) and (u.get('rol') == 'admin' or u.get('permisos') == 'all')


@app.route('/api/checador-movil/estado', methods=['GET'])
def cm_estado():
    """Plantas, checadas de hoy del usuario y, si es admin, las de todos."""
    u = _cm_usuario(request.headers.get('X-Usuario-Email'))
    if not u:
        return jsonify({'error': 'No tienes acceso al checador móvil'}), 403
    hoy = ahora_mx().date()
    desde = datetime.datetime.combine(hoy, datetime.time()) + datetime.timedelta(hours=6)
    filtros = {'metodo': 'eq.Móvil', 'fecha_hora': 'gte.' + desde.isoformat() + 'Z'}
    if not _cm_es_admin(u):
        filtros['empleado_no'] = 'eq.' + u['email']
    try:
        rows = sb.select('checadas', select='id,fecha_hora,empleado_no,nombre,tipo,planta,raw',
                         order='fecha_hora.desc', **filtros)
    except requests.HTTPError:
        rows = []
    for r in rows:
        raw = r.pop('raw', None) or {}
        r['lat'], r['lng'] = raw.get('lat'), raw.get('lng')
        r['distancia_m'], r['foto'] = raw.get('distancia_m'), raw.get('foto')
    return jsonify({'plantas': _cm_plantas(), 'checadas': rows, 'es_admin': _cm_es_admin(u),
                    'usuario': {'nombre': u['nombre'], 'email': u['email']}})


@app.route('/api/checador-movil', methods=['POST'])
def cm_checar():
    email = request.form.get('usuario_email')
    u = _cm_usuario(email)
    if not u:
        return jsonify({'error': 'No tienes acceso al checador móvil'}), 403
    tipo = request.form.get('tipo')
    if tipo not in ('Entrada', 'Salida'):
        return jsonify({'error': 'Elige Entrada o Salida'}), 400
    try:
        lat, lng = float(request.form.get('lat')), float(request.form.get('lng'))
        precision = round(float(request.form.get('precision') or 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'No llegó tu ubicación. Activa el GPS y vuelve a intentar.'}), 400
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify({'error': 'Ubicación inválida'}), 400
    f = request.files.get('foto')
    if not f:
        return jsonify({'error': 'Falta la foto'}), 400
    datos = f.read()
    if not datos or len(datos) > 5 * 1024 * 1024:
        return jsonify({'error': 'La foto está vacía o pasa de 5 MB'}), 400
    ahora = datetime.datetime.utcnow().replace(microsecond=0)
    ruta = 'checador_movil/' + ahora.strftime('%Y%m') + '/' + re.sub(r'[^a-z0-9]', '_', u['email']) + '_' + ahora.strftime('%d%H%M%S') + '.jpg'
    try:
        _asegurar_bucket()
        r = requests.post(SB_URL + '/storage/v1/object/' + ADJ_BUCKET + '/' + ruta,
                          headers=_storage_headers('image/jpeg'), data=datos, timeout=60)
        if r.status_code not in (200, 201):
            return jsonify({'error': 'No se pudo guardar la foto (' + str(r.status_code) + ')'}), 502
    except Exception as e:
        return jsonify({'error': 'No se pudo guardar la foto: ' + str(e)}), 502
    planta, dist = _cm_ubicar(lat, lng)
    fila = {
        'fecha_hora': ahora.isoformat() + 'Z', 'empleado_no': u['email'], 'nombre': u['nombre'],
        'tipo': tipo, 'metodo': 'Móvil', 'planta': planta,
        'serial_no': int.from_bytes(os.urandom(6), 'big'),
        'raw': {'lat': lat, 'lng': lng, 'precision_m': precision, 'distancia_m': dist, 'foto': ruta,
                'agente': (request.headers.get('User-Agent') or '')[:200]},
    }
    try:
        sb.insert('checadas', fila, return_rows=False)
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        return jsonify({'error': 'No se pudo guardar la checada: ' + detalle}), 500
    return jsonify({'ok': True, 'planta': planta, 'distancia_m': dist, 'hora': ahora_mx().strftime('%H:%M')})


@app.route('/api/checador-movil/foto/<path:ruta>', methods=['GET'])
def cm_foto(ruta):
    u = _cm_usuario(request.args.get('u'))
    if not u or '..' in ruta or not ruta.startswith('checador_movil/'):
        return jsonify({'error': 'Sin acceso'}), 403
    if not _cm_es_admin(u) and re.sub(r'[^a-z0-9]', '_', u['email']) + '_' not in ruta:
        return jsonify({'error': 'Sin acceso'}), 403
    r = requests.get(SB_URL + '/storage/v1/object/' + ADJ_BUCKET + '/' + ruta, headers=_storage_headers(), timeout=60)
    if r.status_code != 200:
        return jsonify({'error': 'Foto no encontrada'}), 404
    return send_file(io.BytesIO(r.content), mimetype='image/jpeg')


@app.route('/api/checador-movil/plantas', methods=['POST'])
def cm_guardar_plantas():
    d = request.json or {}
    u = _cm_usuario(d.get('usuario_email'))
    if not _cm_es_admin(u):
        return jsonify({'error': 'Solo un administrador puede cambiar las plantas'}), 403
    plantas = []
    for pl in d.get('plantas') or []:
        try:
            nombre = _qr_limpio(pl.get('nombre'), 60)
            lat, lng, radio = float(pl['lat']), float(pl['lng']), int(float(pl.get('radio_m') or 200))
        except (TypeError, ValueError, KeyError):
            return jsonify({'error': 'Planta inválida'}), 400
        if not nombre or not (-90 <= lat <= 90 and -180 <= lng <= 180) or not 20 <= radio <= 5000:
            return jsonify({'error': 'Revisa nombre, ubicación y radio (20 a 5000 m) de ' + (nombre or 'la planta')}), 400
        plantas.append({'nombre': nombre, 'lat': lat, 'lng': lng, 'radio_m': radio})
    _ck_guardar_ajuste('checador_movil_plantas', plantas)
    return jsonify({'ok': True, 'plantas': plantas})


@app.route('/api/checador-movil/vinculo', methods=['POST'])
def cm_vincular():
    """Vincula al usuario con checador movil con su numero del checador fisico.
    empleado_no vacio = desvincular."""
    d = request.json or {}
    usuario = (d.get('usuario_movil') or '').strip().lower()
    no = (d.get('empleado_no') or '').strip()
    if not usuario:
        return jsonify({'error': 'Falta el usuario'}), 400
    vinc = _ck_vinculos()
    if no:
        vinc[usuario] = no
    else:
        vinc.pop(usuario, None)
    _ck_guardar_ajuste('checador_vinculos', vinc)
    return jsonify({'ok': True, 'vinculos': vinc})


@app.route('/checador/ultimo')
@app.route('/checador/<planta>/ultimo')
def checador_ultimo(planta='matriz'):
    """Muestra el ultimo evento con persona que mando el aparato (diagnostico)."""
    try:
        with open(f'/tmp/checador_ultimo_{planta.lower()}.json') as _fp:
            return app.response_class(_fp.read(), mimetype='application/json')
    except Exception:
        return jsonify({'info': 'aun no hay un evento con persona capturado'}), 200


def _ck_filtros(params):
    """Agrega a la consulta de checadas los filtros desde/hasta/nombre/planta."""
    desde = (request.args.get('desde') or '').strip()
    hasta = (request.args.get('hasta') or '').strip()
    nombre = (request.args.get('nombre') or '').strip()
    planta = (request.args.get('planta') or '').strip()
    # Los dias son de hora de planta (UTC-6), no UTC
    if desde:
        params.append(('fecha_hora', f'gte.{desde}T00:00:00-06:00'))
    if hasta:
        params.append(('fecha_hora', f'lte.{hasta}T23:59:59-06:00'))
    ors = []
    if nombre:
        ors.append(f'nombre.ilike.*{nombre}*,empleado_no.ilike.*{nombre}*')
    if planta == 'Matriz':
        # Las checadas de antes de separar plantas no tienen planta: son de Matriz
        ors.append('planta.eq.Matriz,planta.is.null')
    elif planta == 'Móvil':
        # Checador movil: sus checadas llevan la geocerca como planta
        params.append(('metodo', 'eq.Móvil'))
    elif planta:
        params.append(('planta', f'eq.{planta}'))
    if len(ors) == 1:
        params.append(('or', f'({ors[0]})'))
    elif ors:
        params.append(('and', '(' + ','.join(f'or({o})' for o in ors) + ')'))
    return params


def _hhmm_a_min(s):
    """'08:30' -> 510 minutos. None si no es valido."""
    try:
        h, m = str(s).split(':')[:2]
        return int(h) * 60 + int(m)
    except Exception:
        return None


def _cargar_horarios():
    """Devuelve dict empleado_no -> {entrada, salida, tol} (en minutos)."""
    try:
        filas = sb.select('horarios', select='*')
    except Exception:
        return {}
    h = {}
    for x in filas:
        if not x.get('activo', True):
            continue
        h[str(x.get('empleado_no'))] = {
            'entrada': _hhmm_a_min(x.get('hora_entrada')),
            'break_ini': _hhmm_a_min(x.get('hora_break_ini')),
            'break_fin': _hhmm_a_min(x.get('hora_break_fin')),
            'salida': _hhmm_a_min(x.get('hora_salida')),
            'tol': int(x.get('tolerancia_min') or 10),
        }
    # El turno asignado manda sobre el horario individual
    turnos, asign = _ck_turnos()
    por_id = {t['id']: t for t in turnos}
    for emp, tid in asign.items():
        t = por_id.get(tid)
        if t:
            h[str(emp)] = {'turno': t['nombre'], 'rangos': {
                k: _hhmm_a_min(t.get(k)) for k in
                ('entrada_desde', 'entrada', 'retardo_hasta', 'break_ini',
                 'break_fin', 'salida', 'salida_hasta')},
                'tol': int(t.get('tolerancia_min') or 0)}
    return h


# ---- Turnos: plantillas de horario con rangos, asignables a varios empleados.
# Se guardan en 'ajustes' (JSON): turnos_asistencia = [turno, ...] y
# turnos_asignacion = {empleado_no: turno_id}.
_TURNO_CAMPOS = ('entrada_desde', 'entrada', 'retardo_hasta', 'break_ini',
                 'break_fin', 'salida', 'salida_hasta')


def _ck_turnos():
    try:
        rows = sb.select('ajustes', select='clave,valor',
                         clave='in.(turnos_asistencia,turnos_asignacion)')
        aj = {r['clave']: r['valor'] for r in rows}
        return (json.loads(aj.get('turnos_asistencia') or '[]'),
                json.loads(aj.get('turnos_asignacion') or '{}'))
    except Exception:
        return [], {}


def _ck_guardar_ajuste(clave, valor):
    sb.insert('ajustes', {'clave': clave, 'valor': json.dumps(valor, ensure_ascii=False)},
              upsert=True, on_conflict='clave', return_rows=False)


@app.route('/api/turnos', methods=['GET'])
def turnos_get():
    turnos, asign = _ck_turnos()
    return jsonify({'turnos': turnos, 'asignacion': asign})


@app.route('/api/turnos', methods=['POST'])
def turnos_guardar():
    data = request.get_json(force=True, silent=True) or {}
    limpio = []
    for t in data.get('turnos') or []:
        nombre = (t.get('nombre') or '').strip()
        if not nombre:
            return jsonify({'error': 'Cada turno necesita un nombre'}), 400
        x = {'id': (t.get('id') or '').strip() or os.urandom(4).hex(), 'nombre': nombre,
             'tolerancia_min': int(t.get('tolerancia_min') or 0),
             'dias': t.get('dias') or 'L,M,X,J,V'}
        for k in _TURNO_CAMPOS:
            x[k] = (t.get(k) or '').strip()
        m = {k: _hhmm_a_min(x[k]) for k in _TURNO_CAMPOS}
        for k in ('entrada_desde', 'entrada', 'retardo_hasta', 'salida', 'salida_hasta'):
            if m[k] is None:
                return jsonify({'error': f'Turno "{nombre}": faltan horas de entrada o salida'}), 400
        if not (m['entrada_desde'] <= m['entrada'] <= m['retardo_hasta'] < m['salida'] <= m['salida_hasta']):
            return jsonify({'error': f'Turno "{nombre}": las horas deben ir en orden '
                            '(entrada desde ≤ entrada ≤ retardo hasta < salida ≤ salida hasta)'}), 400
        if (m['break_ini'] is None) != (m['break_fin'] is None):
            return jsonify({'error': f'Turno "{nombre}": pon las dos horas del break o ninguna'}), 400
        limpio.append(x)
    _, asign = _ck_turnos()
    ids = {t['id'] for t in limpio}
    asign = {e: tid for e, tid in asign.items() if tid in ids}  # quita asignaciones de turnos borrados
    _ck_guardar_ajuste('turnos_asistencia', limpio)
    _ck_guardar_ajuste('turnos_asignacion', asign)
    return jsonify({'ok': True, 'turnos': limpio})


@app.route('/api/turnos/asignar', methods=['POST'])
def turnos_asignar():
    """{empleados: [no, ...], turno_id: 'xx' | ''} ('' = quitar turno)."""
    data = request.get_json(force=True, silent=True) or {}
    emps = [str(e).strip() for e in (data.get('empleados') or []) if str(e).strip()]
    tid = (data.get('turno_id') or '').strip()
    if not emps:
        return jsonify({'error': 'Selecciona al menos un empleado'}), 400
    turnos, asign = _ck_turnos()
    if tid and tid not in {t['id'] for t in turnos}:
        return jsonify({'error': 'Ese turno no existe'}), 400
    for e in emps:
        if tid:
            asign[e] = tid
        else:
            asign.pop(e, None)
    _ck_guardar_ajuste('turnos_asignacion', asign)
    return jsonify({'ok': True, 'asignados': len(emps)})


def _ck_a_local(fh):
    """Supabase regresa fecha_hora en UTC; se muestra y se calcula en hora de planta."""
    try:
        d = datetime.datetime.fromisoformat(str(fh).replace('Z', '+00:00'))
        if d.tzinfo is None:
            return str(fh)
        return d.astimezone(TRAZA_TZ).isoformat()
    except Exception:
        return fh


def _ck_tipo_turno(rows, idxs, hor):
    """Clasifica las checadas de un dia con los rangos del turno."""
    r, tol = hor['rangos'], hor['tol']
    ya_entrada = False
    hoy = datetime.datetime.now(TRAZA_TZ).date().isoformat()
    for n, i in enumerate(idxs):
        rows[i]['turno'] = hor['turno']
        actual = (rows[i].get('tipo') or '').strip().lower()
        if actual not in ('', 's.d.'):
            ya_entrada = ya_entrada or 'entrada' in actual
            continue  # el aparato ya mando un estado real
        t = _hhmm_a_min(str(rows[i].get('fecha_hora') or '')[11:16])
        if t is None:
            continue
        retardo = False
        if r['entrada_desde'] <= t <= r['entrada'] + tol:
            tipo = 'Entrada'
        elif t <= r['retardo_hasta']:
            tipo, retardo = 'Entrada (tarde)', True
        elif r['salida'] <= t <= r['salida_hasta']:
            tipo = 'Salida'
        elif t < r['entrada_desde'] or t > r['salida_hasta']:
            tipo = 'Fuera de horario'
        elif not ya_entrada:
            tipo, retardo = 'Entrada (fuera de rango)', True
        elif r['break_ini'] is not None:
            tipo = ('Salida descanso' if abs(t - r['break_ini']) <= abs(t - r['break_fin'])
                    else 'Regreso descanso')
        elif n == len(idxs) - 1 and str(rows[i].get('fecha_hora') or '')[:10] < hoy:
            # Ultima checada de un dia que ya termino, antes de su hora de salida
            tipo = 'Salida anticipada'
        else:
            # Hoy todavia puede checar su salida, o despues hubo mas checadas
            tipo = 'Checada intermedia'
        ya_entrada = ya_entrada or tipo.startswith('Entrada')
        rows[i]['tipo'], rows[i]['retardo'] = tipo, retardo


_CK_REPETIDA_MIN = 5


def _ck_quitar_repetidas(rows, idxs):
    """Si la persona vuelve a checar dentro de 5 min de su checada anterior
    (no vio la confirmacion), la segunda se marca 'Repetida' y no cuenta para
    entrada/salida/retardo. Regresa solo las checadas que si cuentan."""
    validas, ultima = [], None
    for i in idxs:
        try:
            t = datetime.datetime.fromisoformat(str(rows[i].get('fecha_hora')))
        except Exception:
            validas.append(i)
            continue
        if ultima is not None and (t - ultima).total_seconds() <= _CK_REPETIDA_MIN * 60:
            rows[i]['tipo'], rows[i]['retardo'], rows[i]['repetida'] = 'Repetida', False, True
            continue
        validas.append(i)
        ultima = t
    return validas


def _ck_asignar_tipo(rows, horarios=None):
    """Marca Entrada/Salida. Si el empleado tiene turno, usa sus rangos; si tiene
    horario individual, usa la cercania a su hora de entrada/salida y marca
    retardo; si no, alterna (1a del dia=Entrada, 2a=Salida, ...). Respeta el
    estado real del aparato."""
    from collections import defaultdict
    horarios = horarios or {}
    for x in rows:
        x['fecha_hora'] = _ck_a_local(x.get('fecha_hora'))
    grupos = defaultdict(list)
    for i, x in enumerate(rows):
        dia = str(x.get('fecha_hora') or '')[:10]
        emp = str(x.get('empleado_no') or x.get('nombre') or '')
        grupos[(emp, dia)].append(i)

    for (emp, _dia), idxs in grupos.items():
        idxs.sort(key=lambda i: str(rows[i].get('fecha_hora') or ''))
        idxs = _ck_quitar_repetidas(rows, idxs)
        hor = horarios.get(emp)
        if hor and hor.get('rangos'):
            _ck_tipo_turno(rows, idxs, hor)
            continue
        # Puntos del turno definidos (hora, etiqueta), ordenados por hora
        puntos = []
        if hor:
            for campo, etiqueta in (('entrada', 'Entrada'),
                                    ('break_ini', 'Salida descanso'),
                                    ('break_fin', 'Regreso descanso'),
                                    ('salida', 'Salida')):
                if hor.get(campo) is not None:
                    puntos.append((hor[campo], etiqueta))
            puntos.sort()
        for n, i in enumerate(idxs):
            actual = (rows[i].get('tipo') or '').strip().lower()
            if actual not in ('', 's.d.'):
                continue  # el aparato ya mando un estado real
            fh = str(rows[i].get('fecha_hora') or '')
            tmin = _hhmm_a_min(fh[11:16])
            if puntos and tmin is not None:
                # Entrada vale antes o despues de su hora: se elige el punto mas cercano
                hora_pt, etiqueta = min(puntos, key=lambda p: abs(tmin - p[0]))
                rows[i]['retardo'] = False
                if etiqueta == 'Entrada' and tmin > hor['entrada'] + hor['tol']:
                    etiqueta = 'Entrada (tarde)'
                    rows[i]['retardo'] = True
                elif etiqueta == 'Salida' and tmin < hora_pt:
                    etiqueta = 'Salida anticipada'
                rows[i]['tipo'] = etiqueta
            else:
                rows[i]['tipo'] = 'Entrada' if n % 2 == 0 else 'Salida'
    return rows


@app.route('/api/checadas', methods=['GET'])
def checadas_list():
    params = _ck_filtros([('select', '*'), ('order', 'fecha_hora.desc,id.desc')])
    datos = _ck_todas(params)
    return jsonify(_ck_asignar_tipo(datos, _cargar_horarios()))


@app.route('/api/checadas/ultima', methods=['GET'])
def checadas_ultima():
    """Consulta minima para que la pantalla sepa si hay checadas nuevas
    (solo recarga la lista completa cuando este id cambia)."""
    try:
        r = sb.select('checadas', select='id', order='id.desc', limit=1)
        return jsonify({'id': r[0]['id'] if r else 0})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/empleados', methods=['GET'])
def empleados_list():
    """Lista de empleados distintos (de las checadas) + su horario si existe.
    Se usa el nombre y la planta de su checada mas reciente."""
    try:
        chk = _ck_todas([('select', 'empleado_no,nombre,planta,metodo'),
                         ('order', 'fecha_hora.desc,id.desc')])
    except Exception:
        chk = []
    emp = {}
    for x in chk:
        no = str(x.get('empleado_no') or '').strip()
        if not no:
            continue
        movil = x.get('metodo') == 'Móvil'
        if no not in emp:
            emp[no] = {'empleado_no': no, 'nombre': x.get('nombre') or ''}
        # Nombre y planta salen del checador fisico; las del celular traen la geocerca
        if not movil and not emp[no].get('planta'):
            emp[no]['planta'] = x.get('planta') or 'Matriz'
            emp[no]['nombre'] = x.get('nombre') or emp[no]['nombre']
    for e in emp.values():
        e.setdefault('planta', 'Móvil')
    # Personas con checador movil: aparecen aunque todavia no hayan checado
    for m in _cm_habilitados():
        e = emp.setdefault(m['empleado_no'], {'empleado_no': m['empleado_no'], 'nombre': m['nombre']})
        vinculado = m['empleado_no'] != m['usuario_movil']
        pl = e.get('planta')
        e['planta'] = (pl + ' + Móvil') if vinculado and pl and pl != 'Móvil' else 'Móvil'
        e['movil'], e['usuario_movil'], e['vinculado'] = True, m['usuario_movil'], vinculado
    try:
        for h in sb.select('horarios', select='*'):
            no = str(h.get('empleado_no') or '')
            campos = {
                'hora_entrada': h.get('hora_entrada') or '',
                'hora_break_ini': h.get('hora_break_ini') or '',
                'hora_break_fin': h.get('hora_break_fin') or '',
                'hora_salida': h.get('hora_salida') or '',
                'tolerancia_min': h.get('tolerancia_min') if h.get('tolerancia_min') is not None else 10,
                'dias': h.get('dias') or 'L,M,X,J,V,S',
                'activo': h.get('activo', True),
            }
            if no in emp:
                emp[no].update(campos)
            else:
                emp[no] = dict({'empleado_no': no, 'nombre': h.get('nombre') or ''}, **campos)
    except Exception:
        pass
    return jsonify(sorted(emp.values(), key=lambda e: (e.get('nombre') or '').upper()))


@app.route('/api/empleados/import', methods=['POST'])
def empleados_import():
    """Da de alta a las personas del Excel que exporta el checador
    ("Person Information Template": ID, First Name, Last Name, Department).
    Solo agrega a quien no existe; no toca horarios ya capturados."""
    import openpyxl
    f = request.files.get('archivo')
    if not f:
        return jsonify({'error': 'No se recibió archivo'}), 400
    try:
        wb = openpyxl.load_workbook(io.BytesIO(f.read()), read_only=True, data_only=True)
        filas = [['' if c is None else str(c).strip() for c in r]
                 for r in wb.active.iter_rows(values_only=True)]
    except Exception as e:
        return jsonify({'error': f'No se pudo leer el archivo: {e}'}), 400
    # El encabezado esta despues de varias filas de instrucciones
    hi = next((i for i, r in enumerate(filas) if r and _ck_norm(r[0]) == 'id'), None)
    if hi is None:
        return jsonify({'error': 'No encontré la columna ID. Usa el Excel de personas que exporta el checador.'}), 400
    heads = [_ck_norm(h).lstrip('*') for h in filas[hi]]
    col = lambda k: next((i for i, h in enumerate(heads) if k in h), None)
    c_id, c_nom, c_ape = 0, col('first name'), col('last name')
    try:
        existentes = {str(h.get('empleado_no')) for h in sb.select('horarios', select='empleado_no')}
    except Exception as e:
        return jsonify({'error': f'No se pudo leer horarios: {e}'}), 500
    nuevos, leidas = [], 0
    for r in filas[hi + 1:]:
        no = r[c_id] if len(r) > c_id else ''
        if not no:
            continue
        leidas += 1
        if no in existentes:
            continue
        partes = [r[c] for c in (c_nom, c_ape) if c is not None and c < len(r) and r[c]]
        nuevos.append({'empleado_no': no, 'nombre': ' '.join(partes), 'activo': True,
                       'tolerancia_min': 10, 'dias': 'L,M,X,J,V,S'})
        existentes.add(no)
    if nuevos:
        sb.insert('horarios', nuevos, return_rows=False)
    return jsonify({'ok': True, 'leidas': leidas, 'agregadas': len(nuevos)})


# ---- Fotos de empleados: se cargan del Excel "Person Profile Picture" que
# exporta el checador (foto pegada en la fila de cada ID). Se guardan en el
# bucket de Storage como fotos/<empleado_no>.jpg; en ajustes 'fotos_empleados'
# queda {empleado_no: version} para que el navegador sepa quien tiene foto.

def _fotos_mapa():
    try:
        rows = sb.select('ajustes', select='valor', clave='eq.fotos_empleados')
        return json.loads(rows[0]['valor']) if rows else {}
    except Exception:
        return {}


def _fotos_del_excel(datos):
    """Devuelve [(empleado_no, bytes, ext)] del Excel de fotos del checador."""
    import zipfile
    import posixpath
    import xml.etree.ElementTree as ET
    N = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
         'x': 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing',
         'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
         'pr': 'http://schemas.openxmlformats.org/package/2006/relationships'}
    R_ID = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
    z = zipfile.ZipFile(io.BytesIO(datos))
    nombres = set(z.namelist())

    def rels(parte):
        ruta = posixpath.join(posixpath.dirname(parte), '_rels', posixpath.basename(parte) + '.rels')
        if ruta not in nombres:
            return {}
        return {r.get('Id'): posixpath.normpath(posixpath.join(posixpath.dirname(parte), r.get('Target')))
                for r in ET.fromstring(z.read(ruta)).findall('pr:Relationship', N)}

    textos = []
    if 'xl/sharedStrings.xml' in nombres:
        for si in ET.fromstring(z.read('xl/sharedStrings.xml')).findall('m:si', N):
            textos.append(''.join(t.text or '' for t in si.iter('{%s}t' % N['m'])))
    hoja = 'xl/worksheets/sheet1.xml'
    id_por_fila = {}
    for row in ET.fromstring(z.read(hoja)).iter('{%s}row' % N['m']):
        for c in row.findall('m:c', N):
            if re.match(r'^A\d+$', c.get('r') or ''):
                v = c.find('m:v', N)
                val = (v.text or '') if v is not None else ''
                if c.get('t') == 's' and val.isdigit():
                    val = textos[int(val)]
                elif c.get('t') == 'inlineStr':
                    val = ''.join(t.text or '' for t in c.iter('{%s}t' % N['m']))
                id_por_fila[int(row.get('r')) - 1] = val.strip()
    salida = []
    for dibujo in (t for t in rels(hoja).values() if '/drawings/' in t):
        medios = rels(dibujo)
        raiz = ET.fromstring(z.read(dibujo))
        for anc in list(raiz):
            fila = anc.find('x:from/x:row', N)
            blip = anc.find('.//a:blip', N)
            if fila is None or blip is None:
                continue
            emp = id_por_fila.get(int(fila.text))
            media = medios.get(blip.get(R_ID + 'embed'))
            if emp and emp.upper() != 'ID' and media in nombres:
                salida.append((emp, z.read(media), os.path.splitext(media)[1].lower()))
    return salida


@app.route('/api/empleados/fotos', methods=['POST'])
def empleados_fotos_import():
    f = request.files.get('archivo')
    if not f:
        return jsonify({'error': 'No se recibió archivo'}), 400
    try:
        fotos = _fotos_del_excel(f.read())
    except Exception as e:
        return jsonify({'error': f'No se pudo leer el archivo: {e}'}), 400
    if not fotos:
        return jsonify({'error': 'No encontré fotos. Usa el Excel "Person Profile Picture" del checador.'}), 400
    _asegurar_bucket()
    mapa = _fotos_mapa()
    version = datetime.datetime.now().strftime('%Y%m%d%H%M%S')
    ok = 0
    for emp, img, ext in fotos:
        seguro = re.sub(r'[^A-Za-z0-9_-]', '_', emp)
        h = _storage_headers('image/png' if ext == '.png' else 'image/jpeg')
        h['x-upsert'] = 'true'
        r = requests.post(f'{SB_URL}/storage/v1/object/{ADJ_BUCKET}/fotos/{seguro}.img',
                          headers=h, data=img, timeout=60)
        if r.status_code in (200, 201):
            mapa[emp] = version
            ok += 1
        else:
            print(f'[fotos] {emp}: {r.status_code} {r.text[:200]}')
    _ck_guardar_ajuste('fotos_empleados', mapa)
    return jsonify({'ok': True, 'encontradas': len(fotos), 'guardadas': ok})


@app.route('/api/empleados/fotos', methods=['GET'])
def empleados_fotos_mapa():
    return jsonify(_fotos_mapa())


@app.route('/api/empleados/<emp>/foto', methods=['GET'])
def empleado_foto(emp):
    seguro = re.sub(r'[^A-Za-z0-9_-]', '_', emp)
    r = requests.get(f'{SB_URL}/storage/v1/object/{ADJ_BUCKET}/fotos/{seguro}.img',
                     headers=_storage_headers(), timeout=30)
    if r.status_code != 200:
        return jsonify({'error': 'Sin foto'}), 404
    resp = send_file(io.BytesIO(r.content), mimetype=r.headers.get('Content-Type') or 'image/jpeg')
    resp.headers['Cache-Control'] = 'private, max-age=86400'
    return resp


@app.route('/api/horarios', methods=['GET'])
def horarios_list():
    try:
        return jsonify(sb.select('horarios', select='*', order='nombre.asc'))
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/horarios', methods=['POST'])
def horarios_guardar():
    data = request.get_json(force=True, silent=True)
    if data is None:
        return jsonify({'error': 'JSON invalido'}), 400
    filas = data if isinstance(data, list) else [data]
    limpio = []
    for x in filas:
        no = str(x.get('empleado_no') or '').strip()
        if not no:
            continue
        limpio.append({
            'empleado_no': no,
            'nombre': x.get('nombre') or '',
            'hora_entrada': (x.get('hora_entrada') or '').strip() or None,
            'hora_break_ini': (x.get('hora_break_ini') or '').strip() or None,
            'hora_break_fin': (x.get('hora_break_fin') or '').strip() or None,
            'hora_salida': (x.get('hora_salida') or '').strip() or None,
            'tolerancia_min': int(x.get('tolerancia_min') or 10),
            'dias': x.get('dias') or 'L,M,X,J,V,S',
            'activo': bool(x.get('activo', True)),
            'actualizado': datetime.datetime.now(_tz.utc).isoformat(),
        })
    if not limpio:
        return jsonify({'error': 'Sin datos validos'}), 400
    try:
        sb.insert('horarios', limpio, upsert=True, on_conflict='empleado_no',
                  return_rows=False)
        return jsonify({'ok': True, 'guardados': len(limpio)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/horarios')
@app.route('/horarios.html')
def horarios_page():
    html = open('horarios.html', encoding='utf-8').read()
    return html, 200, {'Content-Type': 'text/html; charset=utf-8',
                       'Cache-Control': 'no-store'}


def _ck_todas(params):
    """Trae todas las checadas del filtro: Supabase entrega maximo 1000 por consulta."""
    filas, off = [], 0
    while True:
        r = requests.get(f'{sb.base}/checadas', headers=sb.headers, timeout=30,
                         params=params + [('limit', '1000'), ('offset', str(off))])
        r.raise_for_status()
        lote = r.json()
        filas.extend(lote)
        if len(lote) < 1000:
            return _ck_unificar(filas)
        off += len(lote)


@app.route('/api/checadas/export', methods=['GET'])
def checadas_export():
    # select=* para no fallar si la columna 'planta' aun no existe
    params = _ck_filtros([('select', '*'), ('order', 'fecha_hora.desc,id.desc')])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Fecha y hora', 'Planta', 'No. empleado', 'Nombre', 'Tipo', 'Metodo'])
    for x in _ck_asignar_tipo(_ck_todas(params), _cargar_horarios()):
        w.writerow([x.get('fecha_hora'), x.get('planta') or 'Matriz', x.get('empleado_no'),
                    x.get('nombre'), x.get('tipo'), x.get('metodo')])
    fname = 'checadas_' + datetime.date.today().isoformat() + '.csv'
    return send_file(io.BytesIO(buf.getvalue().encode('utf-8')), as_attachment=True,
                     download_name=fname, mimetype='text/csv')


def _ck_ubic(x):
    """(texto, liga_mapa) de una checada del celular; None si fue en un checador fisico."""
    if (x or {}).get('metodo') != 'Móvil':
        return None
    raw = x.get('raw') or {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    lat, lng, dist = raw.get('lat'), raw.get('lng'), raw.get('distancia_m')
    texto = x.get('planta') or 'Sin ubicación'
    if texto == 'Fuera de planta' and dist is not None:
        texto += ' (a ' + (f'{dist / 1000:.1f} km' if dist >= 1000 else f'{round(dist)} m') + ')'
    url = f'https://maps.google.com/?q={lat},{lng}' if lat is not None and lng is not None else None
    return texto, url


@app.route('/api/checadas/export/excel', methods=['GET'])
def checadas_export_excel():
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    desde = (request.args.get('desde') or '').strip()
    hasta = (request.args.get('hasta') or '').strip()
    planta = (request.args.get('planta') or '').strip()
    params = _ck_filtros([('select', '*'), ('order', 'fecha_hora.asc,id.asc')])
    datos = _ck_asignar_tipo(_ck_todas(params), _cargar_horarios())

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Asistencia'

    # Titulo
    ws.merge_cells('A1:I1')
    c = ws['A1']
    c.value = 'Reporte de Asistencia - ' + (f'Planta {planta}' if planta else 'Todas las plantas')
    c.font = Font(bold=True, size=14, color='FFFFFF')
    c.fill = PatternFill('solid', fgColor='1F5C2E')
    c.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 24

    rango = []
    if desde:
        rango.append('desde ' + desde)
    if hasta:
        rango.append('hasta ' + hasta)
    ws.merge_cells('A2:I2')
    ws['A2'] = ('Rango: ' + ' '.join(rango)) if rango else 'Todas las checadas'
    ws['A2'].font = Font(italic=True, color='5B6560')

    # Encabezados
    heads = ['Fecha', 'Hora', 'Planta', 'No. empleado', 'Nombre', 'Tipo', 'Metodo', 'Retardo', 'Ubicación (celular)']
    hrow = 4
    for i, h in enumerate(heads, 1):
        cell = ws.cell(row=hrow, column=i, value=h)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='2F6B3C')
        cell.alignment = Alignment(horizontal='center')

    rojo = Font(color='B23030', bold=True)
    # Filas
    rownum = hrow + 1
    for x in datos:
        fh = str(x.get('fecha_hora') or '').replace('T', ' ')
        fecha = fh[:10]
        hora = fh[11:19]
        ws.cell(row=rownum, column=1, value=fecha)
        ws.cell(row=rownum, column=2, value=hora)
        ws.cell(row=rownum, column=3, value=x.get('planta') or 'Matriz')
        ws.cell(row=rownum, column=4, value=x.get('empleado_no'))
        ws.cell(row=rownum, column=5, value=x.get('nombre'))
        ctipo = ws.cell(row=rownum, column=6, value=x.get('tipo'))
        ws.cell(row=rownum, column=7, value=x.get('metodo'))
        if x.get('retardo'):
            cret = ws.cell(row=rownum, column=8, value='Sí')
            cret.font = rojo
            ctipo.font = rojo
        ub = _ck_ubic(x)
        if ub:
            cub = ws.cell(row=rownum, column=9, value=ub[0] + (' · ver mapa' if ub[1] else ''))
            if ub[1]:
                cub.hyperlink = ub[1]
            cub.font = Font(color='B23030' if ub[0].startswith('Fuera') else '1565C0',
                            underline='single' if ub[1] else None)
        rownum += 1

    anchos = [12, 10, 14, 16, 34, 18, 12, 10, 34]
    for i, w in enumerate(anchos, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws.freeze_panes = 'A5'

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = 'asistencia_' + datetime.date.today().isoformat() + '.xlsx'
    return send_file(bio, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


_DIAS_ES = ['Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo']
_DIAS_LETRA = ['L', 'M', 'X', 'J', 'V', 'S', 'D']


def _ck_planta_rep(i, fallback=None):
    """Planta(s) de la persona en el reporte: 'Conversion + Movil' si usa las dos.
    fallback = planta de su checador fisico cuando en el rango solo checo en el celular."""
    geo = {pl.get('nombre') for pl in _cm_plantas()} | {'Móvil', 'Fuera de planta'}
    fisicas = [p for p, _ in i['plantas'].most_common() if p not in geo] or ([fallback] if fallback else [])
    movil = i.get('movil') or bool(i.get('con_movil'))
    partes = fisicas[:1] + (['Móvil'] if movil else [])
    return ' + '.join(partes) or 'Matriz'


def _ck_planta_fisica(numeros):
    """{empleado_no: planta} de su checada mas reciente en un checador fisico."""
    out = {}
    numeros = [n for n in numeros if n and '@' not in n]
    if not numeros:
        return out
    try:
        filas = _ck_todas([('select', 'empleado_no,planta'), ('metodo', 'neq.Móvil'),
                           ('empleado_no', 'in.(' + ','.join(f'"{n}"' for n in numeros) + ')'),
                           ('order', 'fecha_hora.desc')])
    except Exception:
        return out
    for f in filas:
        out.setdefault(str(f.get('empleado_no')), f.get('planta') or 'Matriz')
    return out


@app.route('/api/checadas/export/semanal', methods=['GET'])
def checadas_export_semanal():
    """Reporte por persona: entrada y salida de cada dia + llegadas tarde y faltas.
    Con ?planta= sale de esa planta; sin planta es el reporte general.
    Sin desde/hasta toma la semana actual (lunes a hoy)."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.comments import Comment
    from collections import defaultdict, Counter
    planta = (request.args.get('planta') or '').strip()
    hoy = datetime.datetime.now(TRAZA_TZ).date()
    try:
        desde = datetime.date.fromisoformat((request.args.get('desde') or '').strip())
    except ValueError:
        desde = hoy - datetime.timedelta(days=hoy.weekday())
    try:
        hasta = datetime.date.fromisoformat((request.args.get('hasta') or '').strip())
    except ValueError:
        hasta = hoy
    if hasta < desde:
        desde, hasta = hasta, desde
    if (hasta - desde).days > 62:
        return jsonify({'error': 'El rango maximo del reporte es de 2 meses'}), 400

    params = [p for p in _ck_filtros([('select', '*'), ('order', 'fecha_hora.asc,id.asc')])
              if p[0] != 'fecha_hora']
    params += [('fecha_hora', f'gte.{desde}T00:00:00-06:00'),
               ('fecha_hora', f'lte.{hasta}T23:59:59-06:00')]
    horarios = _cargar_horarios()
    datos = _ck_asignar_tipo(_ck_todas(params), horarios)
    turnos, asign = _ck_turnos()
    dias_turno = {t['id']: set((t.get('dias') or '').split(',')) for t in turnos}

    # empleado -> dia -> checadas del dia (ya en orden)
    por_emp = defaultdict(lambda: defaultdict(list))
    info = {}
    for x in datos:
        emp = str(x.get('empleado_no') or x.get('nombre') or '')
        por_emp[emp][str(x.get('fecha_hora') or '')[:10]].append(x)
        i = info.setdefault(emp, {'nombre': x.get('nombre') or '', 'plantas': Counter()})
        i['plantas'][x.get('planta') or 'Matriz'] += 1
        if x.get('metodo') == 'Móvil':
            i['con_movil'] = True

    # Personas con checador movil: salen siempre (si no checaron, con faltas)
    nombre_f = _ck_norm(request.args.get('nombre') or '')
    if planta in ('', 'Móvil'):
        for m in _cm_habilitados():
            if nombre_f and nombre_f not in _ck_norm(m['nombre']) and nombre_f not in m['empleado_no']:
                continue
            por_emp[m['empleado_no']]  # crea la entrada aunque no tenga checadas
            i = info.setdefault(m['empleado_no'], {'nombre': m['nombre'], 'plantas': Counter()})
            i['movil'] = True

    # Quien solo checo en el celular en este rango: su planta del checador fisico
    pl_fisica = _ck_planta_fisica([e for e, i in info.items()
                                   if i.get('movil') or i.get('con_movil')])

    # Dias del reporte: lunes a viernes, mas sabado/domingo si alguien checo
    con_datos = {d for e in por_emp.values() for d in e}
    dias, d = [], desde
    while d <= hasta:
        if d.weekday() < 5 or d.isoformat() in con_datos:
            dias.append(d)
        d += datetime.timedelta(days=1)

    def entrada_salida(lista):
        lista = [x for x in lista if not x.get('repetida')] or lista
        ent = next((x for x in lista if (x.get('tipo') or '').startswith('Entrada')), lista[0])
        sal = None
        for x in reversed(lista):
            if x is not ent and (x.get('tipo') or '').startswith('Salida') and 'descanso' not in x.get('tipo'):
                sal = x
                break
        if (sal is None and len(lista) > 1 and lista[-1] is not ent
                and lista[-1].get('tipo') != 'Checada intermedia'):
            sal = lista[-1]
        return ent, sal

    hm = lambda x: str(x.get('fecha_hora') or '')[11:16]

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Semanal'
    ncol = 3 + len(dias) + 3
    ult = openpyxl.utils.get_column_letter(ncol)
    ws.merge_cells(f'A1:{ult}1')
    ws['A1'] = 'Reporte de asistencia - ' + (f'Planta {planta}' if planta else 'General (todas las plantas)')
    ws['A1'].font = Font(bold=True, size=14, color='FFFFFF')
    ws['A1'].fill = PatternFill('solid', fgColor='1F5C2E')
    ws['A1'].alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 24
    ws.merge_cells(f'A2:{ult}2')
    ws['A2'] = (f'Del {desde.strftime("%d/%m/%Y")} al {hasta.strftime("%d/%m/%Y")} · arriba entrada, abajo salida'
                ' · 📱 = checó en celular (clic para ver el mapa, la nota dice dónde)')
    ws['A2'].font = Font(italic=True, color='5B6560')

    heads = (['Número', 'Nombre', 'Planta']
             + [f'{_DIAS_ES[d.weekday()]}\n{d.strftime("%d/%m")}' for d in dias]
             + ['Llegadas tarde', 'Salidas temprano', 'Faltas'])
    hrow = 4
    fino = Side(style='thin', color='C9D2CC')
    borde = Border(left=fino, right=fino, top=fino, bottom=fino)
    for i, h in enumerate(heads, 1):
        c = ws.cell(row=hrow, column=i, value=h)
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='2F6B3C')
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        c.border = borde
    ws.row_dimensions[hrow].height = 32

    naranja = PatternFill('solid', fgColor='FFE2B8')
    rojo_f = PatternFill('solid', fgColor='FDE0DE')
    centro = Alignment(horizontal='center', vertical='center')
    fila = hrow + 1
    orden = sorted(por_emp, key=lambda e: (info[e]['nombre'] or '').upper())
    for emp in orden:
        tid = asign.get(emp)
        laborables = dias_turno.get(tid)
        tarde = temprano = faltas = 0
        for col, dia in enumerate(dias, 4):
            lista = por_emp[emp].get(dia.isoformat())
            c_ent = ws.cell(row=fila, column=col)
            c_sal = ws.cell(row=fila + 1, column=col)
            if lista:
                ent, sal = entrada_salida(lista)
                c_ent.value = hm(ent)
                if ent.get('retardo'):
                    tarde += 1
                    c_ent.fill = naranja
                    c_ent.font = Font(bold=True, color='9A5B00')
                # Hoy todavia no termina el dia: sin salida se deja en blanco
                c_sal.value = hm(sal) if sal else ('' if dia == hoy else 'Sin salida')
                if not sal:
                    c_sal.font = Font(italic=True, color='9AA39E')
                # Checada del celular: se marca y lleva liga al mapa + ubicacion en nota
                for celda, x in ((c_ent, ent), (c_sal, sal)):
                    ub = _ck_ubic(x) if x else None
                    if ub:
                        celda.value = f'{celda.value} 📱'
                        if ub[1]:
                            celda.hyperlink = ub[1]
                        celda.comment = Comment('Celular: ' + ub[0], 'Asistencia')
                        if not (x is ent and ent.get('retardo')):
                            celda.font = Font(color='1565C0', underline='single' if ub[1] else None,
                                              bold=ub[0].startswith('Fuera'))
                # Salida antes de su hora (segun su turno u horario)
                if sal and 'anticipada' in (sal.get('tipo') or '').lower():
                    temprano += 1
                    c_sal.fill = naranja
                    c_sal.font = Font(bold=True, color='9A5B00',
                                      underline='single' if c_sal.hyperlink else None)
            elif dia <= hoy and (laborables is None and dia.weekday() < 5
                                 or laborables and _DIAS_LETRA[dia.weekday()] in laborables):
                faltas += 1
                c_ent.value = 'Falta'
                c_ent.fill = rojo_f
                c_ent.font = Font(bold=True, color='B23030')
                ws.merge_cells(start_row=fila, start_column=col, end_row=fila + 1, end_column=col)
            for c in (c_ent, c_sal):
                c.alignment = centro
                c.border = borde
        valores = [(1, emp), (2, info[emp]['nombre']),
                   (3, _ck_planta_rep(info[emp], pl_fisica.get(emp))),
                   (ncol - 2, tarde), (ncol - 1, temprano), (ncol, faltas)]
        for col, v in valores:
            ws.merge_cells(start_row=fila, start_column=col, end_row=fila + 1, end_column=col)
            c = ws.cell(row=fila, column=col, value=v)
            c.alignment = Alignment(horizontal='left' if col == 2 else 'center',
                                    vertical='center', wrap_text=True)
            c.border = borde
            ws.cell(row=fila + 1, column=col).border = borde
        if tarde:
            ws.cell(row=fila, column=ncol - 2).font = Font(bold=True, color='9A5B00')
        if temprano:
            ws.cell(row=fila, column=ncol - 1).font = Font(bold=True, color='9A5B00')
        if faltas:
            ws.cell(row=fila, column=ncol).font = Font(bold=True, color='B23030')
        fila += 2

    anchos = [13, 34, 13] + [11] * len(dias) + [13, 13, 9]
    for i, w in enumerate(anchos, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
    ws.freeze_panes = 'D5'

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    sufijo = _ck_norm(planta).replace(' ', '_') if planta else 'general'
    fname = f'asistencia_semanal_{sufijo}_{desde.isoformat()}.xlsx'
    return send_file(bio, as_attachment=True, download_name=fname,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def _ck_norm(s):
    """Normaliza encabezado: minusculas, sin acentos, sin espacios extra."""
    import unicodedata
    s = unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode()
    return s.strip().lower()


def _ck_map_col(headers):
    """Mapea columnas del archivo a nuestros campos, por palabras clave."""
    m = {}
    for i, h in enumerate(headers):
        n = _ck_norm(h)
        if 'nombre' in n or n == 'name' or 'persona' in n:
            m.setdefault('nombre', i)
        elif ('empleado' in n or 'employee' in n or n in ('id', 'no', 'num')
              or 'person id' in n or 'no.' in n or 'numero' in n):
            m.setdefault('empleado_no', i)
        elif 'fecha' in n and 'hora' in n or 'datetime' in n or n == 'time' or 'fecha/hora' in n:
            m.setdefault('fecha_hora', i)
        elif 'fecha' in n or 'date' in n:
            m.setdefault('fecha', i)
        elif 'hora' in n or 'time' in n:
            m.setdefault('hora', i)
        elif ('estado' in n or 'status' in n or 'tipo' in n or 'evento' in n
              or 'check' in n or 'entrada' in n or 'salida' in n):
            m.setdefault('tipo', i)
        elif 'metodo' in n or 'method' in n or 'verif' in n:
            m.setdefault('metodo', i)
    return m


def _ck_serial(empleado, fecha_hora, tipo):
    """Serial estable (crc32) para deduplicar importaciones."""
    import zlib
    base = f'{empleado}|{fecha_hora}|{tipo}'.encode('utf-8')
    return -int(zlib.crc32(base))  # negativo para no chocar con los serial reales del aparato


@app.route('/api/checadas/import', methods=['POST'])
def checadas_import():
    f = request.files.get('archivo')
    if not f:
        return jsonify({'error': 'No se recibió archivo'}), 400
    nombre_arch = (f.filename or '').lower()

    # Leer filas (lista de listas): primera fila = encabezados
    filas = []
    try:
        if nombre_arch.endswith('.xlsx') or nombre_arch.endswith('.xlsm'):
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(f.read()), read_only=True, data_only=True)
            ws = wb.active
            for row in ws.iter_rows(values_only=True):
                filas.append(['' if c is None else c for c in row])
        else:  # csv
            data = f.read().decode('utf-8-sig', 'ignore')
            filas = list(csv.reader(io.StringIO(data)))
    except Exception as e:
        return jsonify({'error': f'No se pudo leer el archivo: {e}'}), 400

    filas = [r for r in filas if any(str(c).strip() for c in r)]
    if len(filas) < 2:
        return jsonify({'error': 'El archivo no tiene datos'}), 400

    planta = (request.form.get('planta') or '').strip() or 'Matriz'
    headers = filas[0]
    m = _ck_map_col(headers)
    if 'nombre' not in m and 'empleado_no' not in m:
        return jsonify({'error': 'No encontré columna de nombre o empleado',
                        'encabezados_detectados': [str(h) for h in headers]}), 400
    if 'fecha_hora' not in m and 'fecha' not in m:
        return jsonify({'error': 'No encontré columna de fecha',
                        'encabezados_detectados': [str(h) for h in headers]}), 400

    def val(row, key):
        i = m.get(key)
        return str(row[i]).strip() if i is not None and i < len(row) else ''

    registros, insertados = 0, 0
    for row in filas[1:]:
        nombre = val(row, 'nombre') or '(sin nombre)'
        empleado = val(row, 'empleado_no')
        if 'fecha_hora' in m:
            fh = val(row, 'fecha_hora')
        else:
            fh = (val(row, 'fecha') + ' ' + val(row, 'hora')).strip()
        if not fh:
            continue
        tipo_raw = val(row, 'tipo')
        tn = _ck_norm(tipo_raw)
        if 'in' in tn or 'entrada' in tn:
            tipo = 'Entrada'
        elif 'out' in tn or 'salida' in tn:
            tipo = 'Salida'
        else:
            tipo = tipo_raw or 's.d.'
        metodo = val(row, 'metodo') or 'Importado'
        registros += 1
        fila = {
            'fecha_hora': fh, 'empleado_no': empleado, 'nombre': nombre,
            'tipo': tipo, 'metodo': metodo,
            'serial_no': _ck_serial(empleado, fh, tipo),
            'raw': {'origen': 'import', 'archivo': f.filename},
            'planta': planta,
        }
        try:
            _ck_guardar(fila)
            insertados += 1
        except Exception as e:
            print(f'[import] error fila: {e}')
    return jsonify({'ok': True, 'leidas': registros, 'cargadas': insertados})


@app.route('/asistencia')
@app.route('/asistencia.html')
def asistencia_page():
    html = open('asistencia.html', encoding='utf-8').read()
    return html, 200, {'Content-Type': 'text/html; charset=utf-8',
                       'Cache-Control': 'no-store'}


# ══════════════════════════════════════════════════════════════════════════
# INVENTARIO DE MATERIA PRIMA (almacen por planta)
# Tablas inv_articulos / inv_movimientos (schema_inventario_mp.sql). La
# existencia no se guarda: se calcula con las entradas menos las salidas
# vigentes (no canceladas), por planta y por lote.
# ══════════════════════════════════════════════════════════════════════════
INV_PLANTAS = ('Termoformado', 'Conversión', 'Tepezalá')
INV_TIPOS_MOV = ('entrada', 'salida')


def _inv_usuario(email):
    """Usuario con acceso al inventario (admin o permiso 'inventario'), o None."""
    email = (email or '').strip().lower()
    if not email:
        return None
    rows = sb.select('users', select='nombre,email,rol,permisos', email='eq.' + email)
    if not rows:
        return None
    u = rows[0]
    permisos = [p.strip() for p in (u.get('permisos') or '').split(',')]
    if u.get('rol') == 'admin' or u.get('permisos') == 'all' or 'inventario' in permisos:
        return u
    return None


def _inv_num(valor):
    try:
        return float(str(valor).replace(',', '').strip())
    except (TypeError, ValueError):
        return None


def _inv_fecha_mx(valor):
    """timestamptz de Supabase -> 'dd/mm/aaaa HH:MM' hora de planta."""
    if not valor:
        return ''
    try:
        dt = datetime.datetime.fromisoformat(str(valor).replace('Z', '+00:00'))
    except ValueError:
        return str(valor)
    if dt.tzinfo is not None:
        dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(hours=6)
    return dt.strftime('%d/%m/%Y %H:%M')


def _inv_siguiente_lote():
    """Lote interno consecutivo del dia, unico para las 3 plantas: MP-AAMMDD-001."""
    prefijo = 'MP-' + ahora_mx().strftime('%y%m%d') + '-'
    ult = sb.select('inv_movimientos', select='lote', lote='like.' + prefijo + '*',
                    order='lote.desc', limit=1)
    n = int(ult[0]['lote'][len(prefijo):]) + 1 if ult and ult[0]['lote'][len(prefijo):].isdigit() else 1
    return prefijo + str(n).zfill(3)


def _inv_existencias(planta, articulo_id=None):
    """{articulo_id: {'stock': n, 'lotes': {lote: n}, 'ultimo': iso}} de una planta."""
    filtros = {'planta': 'eq.' + planta, 'cancelado': 'is.null'}
    if articulo_id:
        filtros['articulo_id'] = 'eq.' + str(articulo_id)
    # PostgREST corta en 1000 filas por consulta: se pagina para sumar todo
    movs, pagina = [], 1000
    while True:
        bloque = sb.select('inv_movimientos', select='articulo_id,tipo,cantidad,lote,fecha',
                           order='id.asc', limit=pagina, offset=len(movs), **filtros)
        movs += bloque
        if len(bloque) < pagina:
            break
    res = {}
    for m in movs:
        e = res.setdefault(m['articulo_id'], {'stock': 0.0, 'lotes': {}, 'ultimo': ''})
        q = float(m['cantidad'] or 0) * (1 if m['tipo'] == 'entrada' else -1)
        e['stock'] += q
        lote = (m.get('lote') or '').strip()
        e['lotes'][lote] = e['lotes'].get(lote, 0.0) + q
        if (m.get('fecha') or '') > e['ultimo']:
            e['ultimo'] = m['fecha']
    return res


@app.route('/api/inv/articulos', methods=['GET'])
def inv_articulos():
    filtros = {} if request.args.get('todos') else {'activo': 'is.true'}
    return jsonify(sb.select('inv_articulos', order='descripcion.asc', **filtros))


@app.route('/api/inv/articulos', methods=['POST'])
def inv_guardar_articulo():
    d = request.json or {}
    if not _inv_usuario(d.get('usuario_email')):
        return jsonify({'error': 'No tienes acceso al inventario'}), 403
    descripcion = (d.get('descripcion') or '').strip()
    if not descripcion:
        return jsonify({'error': 'La descripción es obligatoria'}), 400
    minimos = {}
    for planta, valor in (d.get('minimos') or {}).items():
        n = _inv_num(valor)
        if planta in INV_PLANTAS and n:
            minimos[planta] = n
    data = {
        'codigo': (d.get('codigo') or '').strip().upper() or None,
        'descripcion': descripcion,
        'tipo': (d.get('tipo') or '').strip(),
        'unidad': (d.get('unidad') or 'kg').strip(),
        'minimos': minimos,
        'proveedor': (d.get('proveedor') or '').strip(),
        'notas': (d.get('notas') or '').strip(),
        'activo': bool(d.get('activo', True)),
        'actualizado': datetime.datetime.utcnow().isoformat() + 'Z',
    }
    if data['codigo']:
        dup = sb.select('inv_articulos', select='id', codigo='eq.' + data['codigo'])
        if dup and str(dup[0]['id']) != str(d.get('id') or ''):
            return jsonify({'error': 'Ya existe un artículo con el código ' + data['codigo']}), 400
    if d.get('id'):
        rows = sb.update('inv_articulos', data, id='eq.' + str(int(d['id'])))
    else:
        rows = sb.insert('inv_articulos', data)
    return jsonify({'ok': True, 'articulo': rows[0] if rows else None})


@app.route('/api/inv/articulos/<int:art_id>', methods=['DELETE'])
def inv_borrar_articulo(art_id):
    if not _inv_usuario(request.args.get('usuario_email')):
        return jsonify({'error': 'No tienes acceso al inventario'}), 403
    if sb.select('inv_movimientos', select='id', articulo_id='eq.' + str(art_id), limit=1):
        return jsonify({'error': 'El artículo ya tiene movimientos; desactívalo en lugar de borrarlo'}), 400
    sb.delete('inv_articulos', return_rows=False, id='eq.' + str(art_id))
    return jsonify({'ok': True})


def _inv_lista_existencias(planta):
    exist = _inv_existencias(planta)
    out = []
    for a in sb.select('inv_articulos', order='descripcion.asc'):
        e = exist.get(a['id'])
        if not a.get('activo') and not (e and round(e['stock'], 3)):
            continue
        e = e or {'stock': 0.0, 'lotes': {}, 'ultimo': ''}
        minimo = float((a.get('minimos') or {}).get(planta) or 0)
        out.append(dict(a,
            stock=round(e['stock'], 3),
            minimo=minimo,
            bajo_minimo=bool(minimo) and e['stock'] <= minimo,
            lotes=[{'lote': l, 'stock': round(q, 3)} for l, q in sorted(e['lotes'].items()) if round(q, 3)],
            ultimo_mov=_inv_fecha_mx(e['ultimo'])))
    return out


@app.route('/api/inv/existencias', methods=['GET'])
def inv_existencias():
    planta = request.args.get('planta', '')
    if planta not in INV_PLANTAS:
        return jsonify({'error': 'Planta no válida'}), 400
    return jsonify(_inv_lista_existencias(planta))


def _inv_buscar_movimientos(args):
    filtros = {'planta': 'eq.' + args.get('planta', '')}
    if args.get('articulo_id'):
        filtros['articulo_id'] = 'eq.' + str(int(args['articulo_id']))
    rango = []
    if re.match(r'^\d{4}-\d{2}-\d{2}$', args.get('desde') or ''):
        rango.append('fecha.gte.' + args['desde'] + 'T00:00:00-06:00')
    if re.match(r'^\d{4}-\d{2}-\d{2}$', args.get('hasta') or ''):
        rango.append('fecha.lte.' + args['hasta'] + 'T23:59:59-06:00')
    if rango:
        filtros['and'] = '(' + ','.join(rango) + ')'
    limite = int(args.get('limit') or 500)
    movs = sb.select('inv_movimientos', order='fecha.desc,id.desc', limit=limite, **filtros)
    arts = {a['id']: a for a in sb.select('inv_articulos', select='id,codigo,descripcion,unidad')}
    for m in movs:
        a = arts.get(m['articulo_id']) or {}
        m['codigo'] = a.get('codigo') or ''
        m['descripcion'] = a.get('descripcion') or ''
        m['unidad'] = a.get('unidad') or ''
        m['fecha_mx'] = _inv_fecha_mx(m.get('fecha'))
    return movs


@app.route('/api/inv/movimientos', methods=['GET'])
def inv_movimientos():
    if request.args.get('planta', '') not in INV_PLANTAS:
        return jsonify({'error': 'Planta no válida'}), 400
    return jsonify(_inv_buscar_movimientos(request.args))


@app.route('/api/inv/movimientos', methods=['POST'])
def inv_registrar_movimiento():
    d = request.json or {}
    u = _inv_usuario(d.get('usuario_email'))
    if not u:
        return jsonify({'error': 'No tienes acceso al inventario'}), 403
    planta = d.get('planta', '')
    tipo = d.get('tipo', '')
    if planta not in INV_PLANTAS or tipo not in INV_TIPOS_MOV:
        return jsonify({'error': 'Planta o tipo de movimiento no válido'}), 400
    try:
        art_id = int(d.get('articulo_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Selecciona un artículo'}), 400
    art = sb.select('inv_articulos', select='id,descripcion,unidad,activo', id='eq.' + str(art_id))
    if not art or not art[0].get('activo'):
        return jsonify({'error': 'Artículo no encontrado o inactivo'}), 400
    cantidad = _inv_num(d.get('cantidad'))
    if not cantidad or cantidad <= 0:
        return jsonify({'error': 'La cantidad debe ser mayor a 0'}), 400
    lote = (d.get('lote') or '').strip().upper()
    if tipo == 'entrada':
        lote = _inv_siguiente_lote()
    if tipo == 'salida':
        e = _inv_existencias(planta, art_id).get(art_id) or {'stock': 0.0, 'lotes': {}}
        disponible = e['lotes'].get(lote, 0.0) if lote else e['stock']
        if cantidad > round(disponible, 3):
            donde = ' del lote ' + lote if lote else ''
            return jsonify({'error': f'Solo hay {round(disponible, 3)} {art[0]["unidad"]}{donde} en {planta}'}), 400
    fecha = (d.get('fecha') or '').strip()   # 'aaaa-mm-ddTHH:MM' hora de planta
    if fecha:
        if not re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$', fecha):
            return jsonify({'error': 'Fecha no válida'}), 400
        fecha += ':00-06:00'
    else:
        fecha = datetime.datetime.utcnow().isoformat() + 'Z'
    fila = {
        'articulo_id': art_id, 'planta': planta, 'tipo': tipo, 'cantidad': cantidad,
        'lote': lote,
        'lote_proveedor': (d.get('lote_proveedor') or '').strip().upper() if tipo == 'entrada' else '',
        'proveedor': (d.get('proveedor') or '').strip() if tipo == 'entrada' else '',
        'referencia': (d.get('referencia') or '').strip(),
        'destino': (d.get('destino') or '').strip() if tipo == 'salida' else '',
        'notas': (d.get('notas') or '').strip(),
        'fecha': fecha,
        'usuario_email': u['email'], 'usuario_nombre': u['nombre'],
    }
    try:
        try:
            rows = sb.insert('inv_movimientos', fila)
        except requests.HTTPError as e:
            # Tabla creada antes de existir la columna lote_proveedor: se guarda
            # igual y el lote del proveedor queda en las notas.
            if 'lote_proveedor' not in (e.response.text if e.response is not None else ''):
                raise
            lote_prov = fila.pop('lote_proveedor')
            if lote_prov:
                fila['notas'] = ('Lote prov.: ' + lote_prov + '. ' + fila['notas']).strip()
            rows = sb.insert('inv_movimientos', fila)
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        print(f'[inventario] error al guardar movimiento: {detalle}')
        return jsonify({'error': 'No se pudo guardar en la base de datos: ' + detalle}), 500
    return jsonify({'ok': True, 'lote': lote, 'movimiento': rows[0] if rows else None})


@app.route('/api/inv/movimientos/<int:mov_id>/cancelar', methods=['POST'])
def inv_cancelar_movimiento(mov_id):
    """Solo admin. No borra: marca el movimiento como cancelado (deja de contar)."""
    d = request.json or {}
    u = _inv_usuario(d.get('usuario_email'))
    if not u or u.get('rol') != 'admin':
        return jsonify({'error': 'Solo un administrador puede cancelar movimientos'}), 403
    motivo = (d.get('motivo') or '').strip()
    if not motivo:
        return jsonify({'error': 'Escribe el motivo de la cancelación'}), 400
    rows = sb.select('inv_movimientos', select='id,articulo_id,planta,tipo,cantidad,lote,cancelado', id='eq.' + str(mov_id))
    if not rows:
        return jsonify({'error': 'Movimiento no encontrado'}), 404
    m = rows[0]
    if m.get('cancelado'):
        return jsonify({'error': 'El movimiento ya estaba cancelado'}), 400
    if m['tipo'] == 'entrada':
        # Cancelar una entrada no puede dejar existencia negativa (ya se consumio)
        e = _inv_existencias(m['planta'], m['articulo_id']).get(m['articulo_id']) or {'stock': 0.0, 'lotes': {}}
        lote = (m.get('lote') or '').strip()
        disponible = e['lotes'].get(lote, 0.0) if lote else e['stock']
        if float(m['cantidad']) > round(disponible, 3):
            return jsonify({'error': 'No se puede cancelar: ese material ya tiene salidas. Cancela primero las salidas.'}), 400
    sb.update('inv_movimientos', {'cancelado': {
        'fecha': ahora_mx().strftime('%d/%m/%Y %H:%M'), 'email': u['email'],
        'nombre': u['nombre'], 'motivo': motivo}}, return_rows=False, id='eq.' + str(mov_id))
    return jsonify({'ok': True})


def _inv_excel(titulo, encabezados, filas, anchos):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = titulo[:31]
    ws.append(encabezados)
    for c in ws[1]:
        c.font = Font(bold=True, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor='1F5C2E')
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
    for f in filas:
        ws.append(f)
    for i, w in enumerate(anchos, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = 'A2'
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@app.route('/api/inv/existencias/excel', methods=['GET'])
def inv_existencias_excel():
    planta = request.args.get('planta', '')
    if planta not in INV_PLANTAS:
        return jsonify({'error': 'Planta no válida'}), 400
    filas = [[a.get('codigo') or '', a['descripcion'], a.get('tipo') or '', a.get('unidad') or '',
              a['stock'], a['minimo'] or '', 'BAJO MÍNIMO' if a['bajo_minimo'] else '',
              ', '.join(f"{l['lote'] or 's/lote'}: {l['stock']}" for l in a['lotes']),
              a.get('proveedor') or '', a['ultimo_mov']] for a in _inv_lista_existencias(planta)]
    buf = _inv_excel('Existencias', ['CÓDIGO', 'DESCRIPCIÓN', 'TIPO', 'UNIDAD', 'EXISTENCIA', 'MÍNIMO',
                                     'ESTADO', 'LOTES', 'PROVEEDOR', 'ÚLTIMO MOVIMIENTO'],
                     filas, [14, 40, 16, 9, 12, 10, 14, 40, 24, 18])
    nombre = f"Existencias_MP_{_norm(planta).title()}_{ahora_mx().strftime('%Y-%m-%d')}.xlsx"
    return send_file(buf, as_attachment=True, download_name=nombre,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/api/inv/movimientos/excel', methods=['GET'])
def inv_movimientos_excel():
    planta = request.args.get('planta', '')
    if planta not in INV_PLANTAS:
        return jsonify({'error': 'Planta no válida'}), 400
    args = request.args.to_dict()
    args['limit'] = 20000
    filas = [[m['fecha_mx'], m['tipo'].upper(), m['codigo'], m['descripcion'],
              float(m['cantidad']), m['unidad'], m.get('lote') or '', m.get('lote_proveedor') or '',
              m.get('proveedor') or '',
              m.get('referencia') or '', m.get('destino') or '', m.get('usuario_nombre') or '',
              ('CANCELADO: ' + (m['cancelado'].get('motivo') or '')) if m.get('cancelado') else '',
              m.get('notas') or ''] for m in _inv_buscar_movimientos(args)]
    buf = _inv_excel('Movimientos', ['FECHA', 'TIPO', 'CÓDIGO', 'DESCRIPCIÓN', 'CANTIDAD', 'UNIDAD', 'LOTE', 'LOTE PROV.',
                                     'PROVEEDOR', 'REFERENCIA', 'DESTINO', 'REGISTRÓ', 'ESTADO', 'NOTAS'],
                     filas, [16, 9, 14, 36, 11, 8, 16, 14, 22, 18, 18, 22, 24, 30])
    nombre = f"Movimientos_MP_{_norm(planta).title()}_{ahora_mx().strftime('%Y-%m-%d')}.xlsx"
    return send_file(buf, as_attachment=True, download_name=nombre,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# ══════════════════════════════════════════════════════════════════════════
# INFORMACION QR: se lee un QR con la camara y se guarda con el motivo de la
# persona (tabla qr_registros, schema_qr_registros.sql). El navegador separa
# el contenido en campos (vCard, JSON, "Clave: valor") y los manda en 'datos'.
# ══════════════════════════════════════════════════════════════════════════
def _qr_usuario(email):
    """Usuario con acceso al modulo (admin o permiso 'qr'), o None."""
    email = (email or '').strip().lower()
    if not email:
        return None
    rows = sb.select('users', select='nombre,email,rol,permisos', email='eq.' + email)
    if not rows:
        return None
    u = rows[0]
    permisos = [p.strip() for p in (u.get('permisos') or '').split(',')]
    if u.get('rol') == 'admin' or u.get('permisos') == 'all' or 'qr' in permisos:
        return u
    return None


def _qr_limpio(valor, maximo):
    """Texto sin caracteres de control (Postgres y Excel los rechazan)."""
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', str(valor or '')).strip()[:maximo]


def _qr_buscar(desde, hasta, limite=None):
    """Registros del periodo, recientes primero. Sin limite pagina todo (tope de 1000 de PostgREST)."""
    filtros, rango = {}, []
    if re.match(r'^\d{4}-\d{2}-\d{2}$', desde or ''):
        rango.append('fecha.gte.' + desde + 'T00:00:00-06:00')
    if re.match(r'^\d{4}-\d{2}-\d{2}$', hasta or ''):
        rango.append('fecha.lte.' + hasta + 'T23:59:59-06:00')
    if rango:
        filtros['and'] = '(' + ','.join(rango) + ')'
    regs, pagina = [], min(limite or 1000, 1000)
    while True:
        bloque = sb.select('qr_registros', order='fecha.desc,id.desc', limit=pagina, offset=len(regs), **filtros)
        regs += bloque
        if limite or len(bloque) < pagina:
            break
    for r in regs:
        r['fecha_mx'] = _inv_fecha_mx(r.get('fecha'))
    return regs


QR_ARCHIVO_PRESENTACION = 'presentacion-adpack.pdf'


def _qr_enviar_presentacion(registro, u):
    """Manda la presentacion al correo del registro y anota el resultado en sus datos."""
    datos = registro.get('datos') or []
    correo = next((limpiar_email(c['v']) for c in datos if limpiar_email(c['v'])), '')
    if not correo:
        return False, 'El registro no tiene correo'
    nombre = next((c['v'] for c in datos if c['k'].lower() == 'nombre'), '')
    saludo = 'Buen día, ' + html_escape(nombre) + ':' if nombre else 'Buen día:'
    html = ('<p>' + saludo + '</p>'
            '<p>Muchas gracias por visitarnos en nuestro stand en el 6to Encuentro Automotriz B2B de Norteamérica.</p>'
            '<p>Adjunto encontrarás nuestra presentación corporativa.</p>'
            '<p>En breve, nuestro equipo de especialistas se pondrá en contacto contigo para revisar a detalle '
            'el tema de tu interés con base a tu visita al stand.</p>'
            '<p>Gracias.</p>'
            '<p>Saludos,<br>' + html_escape(u['nombre']) + '<br>AD-PACK<br>'
            'Tel. <a href="tel:+524499127615">+52 449 912 7615</a> / <a href="tel:+524499969629">+52 449 996 9629</a><br>'
            '<a href="https://www.ad-pack.com.mx">www.ad-pack.com.mx</a></p>')
    try:
        with open(QR_ARCHIVO_PRESENTACION, 'rb') as f:
            pdf = f.read()
    except OSError as e:
        ok, error = False, 'No se encontró la presentación: ' + str(e)
    else:
        ok, error = enviar_correo(correo, 'Presentación de AD-PACK', html, nombre_remitente=u['nombre'],
                                  responder_a=u['email'], adjunto_pdf=('Presentacion_AD-PACK.pdf', pdf))
    estado = ('Enviada ' if ok else 'No enviada ') + ahora_mx().strftime('%d/%m/%Y %H:%M')
    nuevos = [c for c in datos if c['k'] != 'Presentación'] + [{'k': 'Presentación', 'v': estado}]
    try:
        sb.update('qr_registros', {'datos': nuevos}, return_rows=False, id='eq.' + str(registro['id']))
    except requests.HTTPError as e:
        print(f'[qr] no se pudo anotar el envio del registro {registro["id"]}: {e}')
    if not ok:
        print(f'[qr] no se pudo enviar la presentacion del registro {registro["id"]}: {error}')
    return ok, error


@app.route('/api/qr/registros/<int:reg_id>/enviar', methods=['POST'])
def qr_reenviar_presentacion(reg_id):
    u = _qr_usuario((request.json or {}).get('usuario_email'))
    if not u:
        return jsonify({'error': 'No tienes acceso a Información QR'}), 403
    rows = sb.select('qr_registros', id='eq.' + str(reg_id))
    if not rows:
        return jsonify({'error': 'Registro no encontrado'}), 404
    ok, error = _qr_enviar_presentacion(rows[0], u)
    return jsonify({'ok': ok, 'error': error})


@app.route('/api/qr/registros', methods=['GET'])
def qr_registros():
    if not _qr_usuario(request.headers.get('X-Usuario-Email')):
        return jsonify({'error': 'No tienes acceso a Información QR'}), 403
    try:
        return jsonify(_qr_buscar(request.args.get('desde'), request.args.get('hasta'), limite=500))
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        print(f'[qr] error al consultar: {detalle}')
        return jsonify({'error': 'No se pudieron cargar los registros: ' + detalle}), 500


@app.route('/api/qr/registros', methods=['POST'])
def qr_guardar_registro():
    d = request.json or {}
    u = _qr_usuario(d.get('usuario_email'))
    if not u:
        return jsonify({'error': 'No tienes acceso a Información QR'}), 403
    contenido = _qr_limpio(d.get('contenido'), 4000)
    motivo = _qr_limpio(d.get('motivo'), 1000)
    if not contenido:
        return jsonify({'error': 'El QR no trae información'}), 400
    if not motivo:
        return jsonify({'error': 'Escribe el motivo'}), 400
    datos = []
    for c in (d.get('datos') if isinstance(d.get('datos'), list) else [])[:50]:
        if isinstance(c, dict) and _qr_limpio(c.get('v'), 1):
            datos.append({'k': _qr_limpio(c.get('k'), 60) or 'Contenido', 'v': _qr_limpio(c.get('v'), 4000)})
    fila = {'contenido': contenido, 'datos': datos, 'motivo': motivo,
            'usuario_email': u['email'], 'usuario_nombre': u['nombre']}
    try:
        rows = sb.insert('qr_registros', fila)
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        print(f'[qr] error al guardar: {detalle}')
        return jsonify({'error': 'No se pudo guardar en la base de datos: ' + detalle}), 500
    # El registro ya quedo guardado: si el correo falla se puede reenviar desde la lista
    enviado, error = None, None
    if d.get('enviar_presentacion') and rows:
        enviado, error = _qr_enviar_presentacion(rows[0], u)
    return jsonify({'ok': True, 'registro': rows[0] if rows else None, 'correo_enviado': enviado, 'correo_error': error})


# ─── Hora por Hora: produccion por maquina, capturada por el operador ───────
# Tabla produccion_hora (schema_produccion_hora.sql). Una fila por
# fecha + turno + maquina + hora; volver a guardar la misma hora la actualiza.

def _hxh_usuario(email):
    """Usuario con acceso al modulo (admin o permiso 'hxh'), o None."""
    email = (email or '').strip().lower()
    if not email:
        return None
    rows = sb.select('users', select='nombre,email,rol,permisos', email='eq.' + email)
    if not rows:
        return None
    u = rows[0]
    permisos = [p.strip() for p in (u.get('permisos') or '').split(',')]
    if u.get('rol') == 'admin' or u.get('permisos') == 'all' or 'hxh' in permisos:
        return u
    return None


def _hxh_entero(valor):
    try:
        return max(0, min(int(float(valor or 0)), 10_000_000))
    except (TypeError, ValueError):
        return 0


# Metas editables: hxh_catalogo.json trae los valores base y en 'ajustes'
# (clave hxh_metas) se guardan los cambios hechos desde la app:
# {"meta_h": {"ESTACION||DESCRIPCION": 92}, "minutos_turno": 510}.
# Solo los correos de "editores_metas" del catalogo pueden cambiarlas.
def _hxh_catalogo_base():
    with open('hxh_catalogo.json', encoding='utf-8') as f:
        return json.load(f)


def _hxh_renombres():
    try:
        return _hxh_catalogo_base().get('renombres_estaciones') or {}
    except Exception:
        return {}


def _hxh_mid_nuevo(mid, ren=None):
    """maquina_id con el nombre actual de la estacion ('MESA 1#2' -> 'MESA 1 TERMOFORMADO#2')."""
    ren = _hxh_renombres() if ren is None else ren
    est, _, slot = (mid or '').partition('#')
    est = ren.get(est, est)
    return est + ('#' + slot if slot else '')


def _hxh_metas_guardadas():
    try:
        rows = sb.select('ajustes', select='valor', clave='eq.hxh_metas')
        g = json.loads(rows[0]['valor']) if rows and rows[0].get('valor') else {}
    except Exception:
        return {}
    # Estaciones renombradas: pasar sus metas, costos y productos al nombre nuevo
    ren = _hxh_renombres()
    if ren:
        def clave(k):
            est, sep, desc = k.partition('||')
            return ren.get(est, est) + sep + desc
        for campo in ('meta_h', 'costo', 'color'):
            if isinstance(g.get(campo), dict):
                g[campo] = {clave(k): v for k, v in g[campo].items()}
        if isinstance(g.get('eliminados'), list):
            g['eliminados'] = [clave(k) for k in g['eliminados']]
        if isinstance(g.get('agregados'), list):
            for c in g['agregados']:
                c['estacion'] = ren.get(c.get('estacion'), c.get('estacion'))
    return g


def _hxh_puede_editar_metas(cat, email):
    """Correos de 'editores_metas' del catalogo o usuarios con el permiso 'hxh_metas'
    (se marca en Configuracion > Usuarios). Ser admin no lo da por si solo."""
    email = (email or '').strip().lower()
    if not email:
        return False
    if email in [e.strip().lower() for e in cat.get('editores_metas') or []]:
        return True
    try:
        rows = sb.select('users', select='permisos', email='eq.' + email)
    except Exception:
        return False
    permisos = [p.strip() for p in ((rows[0].get('permisos') if rows else '') or '').split(',')]
    return 'hxh_metas' in permisos


def _hxh_aplicar_productos(cat, guardadas):
    """Catalogo final: base del JSON - eliminados + agregados desde la app, con su Meta/h guardada."""
    eliminados = set(guardadas.get('eliminados') or [])
    lista = [c for c in cat.get('catalogo', []) if c['estacion'] + '||' + c['descripcion'] not in eliminados]
    claves = {c['estacion'] + '||' + c['descripcion'] for c in lista}
    for c in guardadas.get('agregados') or []:
        if c['estacion'] + '||' + c['descripcion'] not in claves:
            lista.append(dict(c)); claves.add(c['estacion'] + '||' + c['descripcion'])
    metas_h = guardadas.get('meta_h') or {}
    costos = guardadas.get('costo') or {}
    colores = guardadas.get('color') or {}
    for c in lista:
        clave = c['estacion'] + '||' + c['descripcion']
        if clave in metas_h:
            c['meta_h'] = metas_h[clave]
        c['costo'] = costos.get(clave, c.get('costo', 0))
        if colores.get(clave):
            c['color'] = colores[clave]
    cat['catalogo'] = lista
    return claves


@app.route('/api/hxh/catalogo', methods=['GET'])
def hxh_catalogo():
    """Estaciones, descripciones con Meta/h, operadores por horario de comida y tipos de perdida."""
    email = request.headers.get('X-Usuario-Email')
    if not _hxh_usuario(email):
        return jsonify({'error': 'No tienes acceso a Hora por Hora'}), 403
    cat = _hxh_catalogo_base()
    guardadas = _hxh_metas_guardadas()
    _hxh_aplicar_productos(cat, guardadas)
    if guardadas.get('minutos_turno'):
        cat['minutos_turno'] = guardadas['minutos_turno']
    cat['meta_scrap_pct'] = guardadas.get('meta_scrap_pct', cat.get('meta_scrap_pct', 3))
    if isinstance(guardadas.get('operadores'), dict):
        cat['operadores'] = guardadas['operadores']
    cat['puede_editar_metas'] = _hxh_puede_editar_metas(cat, email)
    cat.pop('editores_metas', None)
    return jsonify(cat)


@app.route('/api/hxh/metas', methods=['POST'])
def hxh_guardar_metas():
    """Guarda Meta/h por estacion+descripcion y minutos del turno (solo editores autorizados)."""
    d = request.json or {}
    cat = _hxh_catalogo_base()
    if not (_hxh_usuario(d.get('usuario_email')) and _hxh_puede_editar_metas(cat, d.get('usuario_email'))):
        return jsonify({'error': 'No tienes permiso para cambiar las metas'}), 403
    guardadas = _hxh_metas_guardadas()
    # Combinaciones Estacion + Descripcion dadas de baja o de alta desde la app
    eliminados = set(guardadas.get('eliminados') or [])
    agregados = [c for c in guardadas.get('agregados') or []]
    for clave in d.get('eliminar') or []:
        clave = _qr_limpio(clave, 200)
        eliminados.add(clave)
        agregados = [c for c in agregados if c['estacion'] + '||' + c['descripcion'] != clave]
    for c in d.get('agregar') or []:
        est = _qr_limpio(c.get('estacion'), 40)
        desc = ' '.join(_qr_limpio(c.get('descripcion'), 120).split())
        if est not in cat.get('estaciones', []) or not desc:
            return jsonify({'error': 'Producto inválido: falta estación o descripción'}), 400
        clave = est + '||' + desc
        eliminados.discard(clave)
        agregados = [x for x in agregados if x['estacion'] + '||' + x['descripcion'] != clave]
        agregados.append({'estacion': est, 'descripcion': desc, 'meta_h': 0})
    guardadas['eliminados'] = sorted(eliminados)
    guardadas['agregados'] = agregados
    validas = _hxh_aplicar_productos(_hxh_catalogo_base(), guardadas)
    metas_h = guardadas.get('meta_h') or {}
    for clave in list(metas_h):
        if clave not in validas:
            del metas_h[clave]
    # Costo por pieza (para valorizar el scrap)
    costos = guardadas.get('costo') or {}
    for clave in list(costos):
        if clave not in validas:
            del costos[clave]
    for clave, valor in (d.get('costo') or {}).items():
        if clave not in validas:
            continue
        try:
            v = round(float(valor), 4)
        except (TypeError, ValueError):
            return jsonify({'error': 'Costo inválido en ' + clave.replace('||', ' · ')}), 400
        if not 0 <= v <= 1e7:
            return jsonify({'error': 'Costo inválido en ' + clave.replace('||', ' · ')}), 400
        costos[clave] = v
    guardadas['costo'] = costos
    # Color con que se marca la Meta/h ('#rrggbb'; vacio = sin color)
    colores = {k: v for k, v in (guardadas.get('color') or {}).items() if k in validas}
    for clave, valor in (d.get('color') or {}).items():
        if clave not in validas:
            continue
        valor = str(valor or '').strip().lower()
        if not valor:
            colores.pop(clave, None)
        elif re.fullmatch(r'#[0-9a-f]{6}', valor):
            colores[clave] = valor
        else:
            return jsonify({'error': 'Color inválido en ' + clave.replace('||', ' · ')}), 400
    guardadas['color'] = colores
    for clave, valor in (d.get('meta_h') or {}).items():
        if clave not in validas:
            continue
        try:
            v = round(float(valor), 2)
        except (TypeError, ValueError):
            return jsonify({'error': 'Meta/h inválida en ' + clave.replace('||', ' · ')}), 400
        if not 0 <= v <= 1e7:
            return jsonify({'error': 'Meta/h inválida en ' + clave.replace('||', ' · ')}), 400
        metas_h[clave] = v
    guardadas['meta_h'] = metas_h
    if 'minutos_turno' in d:
        m = _hxh_entero(d.get('minutos_turno'))
        if not 60 <= m <= 720:
            return jsonify({'error': 'Minutos del turno debe estar entre 60 y 720'}), 400
        guardadas['minutos_turno'] = m
    if 'meta_scrap_pct' in d:
        try:
            ms = round(float(d.get('meta_scrap_pct')), 2)
        except (TypeError, ValueError):
            return jsonify({'error': 'Meta de scrap inválida'}), 400
        if not 0 <= ms <= 100:
            return jsonify({'error': 'La meta de scrap debe estar entre 0 y 100%'}), 400
        guardadas['meta_scrap_pct'] = ms
    if isinstance(d.get('operadores'), dict):
        ops, vistos = {}, set()
        for franja in ('11-12', '12-1'):
            lista = []
            for nombre in d['operadores'].get(franja) or []:
                nombre = ' '.join(_qr_limpio(nombre, 80).split())
                if not nombre:
                    continue
                if nombre.lower() in vistos:
                    return jsonify({'error': nombre + ' está capturado más de una vez. Cada operador va en un solo horario de comida.'}), 400
                vistos.add(nombre.lower())
                lista.append(nombre)
            ops[franja] = lista
        guardadas['operadores'] = ops
    guardadas['actualizado_por'] = (d.get('usuario_email') or '').strip().lower()
    guardadas['actualizado'] = datetime.datetime.utcnow().isoformat() + 'Z'
    try:
        _ck_guardar_ajuste('hxh_metas', guardadas)
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        return jsonify({'error': 'No se pudieron guardar las metas: ' + detalle}), 500
    return jsonify({'ok': True})


@app.route('/api/hxh', methods=['GET'])
def hxh_listar():
    if not _hxh_usuario(request.headers.get('X-Usuario-Email')):
        return jsonify({'error': 'No tienes acceso a Hora por Hora'}), 403
    fecha = request.args.get('fecha') or ''
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', fecha):
        return jsonify({'error': 'Fecha inválida'}), 400
    filtros = {'fecha': 'eq.' + fecha}
    if request.args.get('turno'):
        filtros['turno'] = 'eq.' + _qr_limpio(request.args.get('turno'), 5)
    if request.args.get('maquina'):
        filtros['maquina_id'] = 'eq.' + _qr_limpio(request.args.get('maquina'), 40)
    try:
        rows = sb.select('produccion_hora', order='maquina_id.asc,hora.asc', **filtros)
        ren = _hxh_renombres()
        for r in rows:
            r['maquina_id'] = _hxh_mid_nuevo(r['maquina_id'], ren)
        return jsonify(rows)
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        return jsonify({'error': 'No se pudieron cargar los datos: ' + detalle}), 500


@app.route('/api/hxh', methods=['POST'])
def hxh_guardar():
    d = request.json or {}
    u = _hxh_usuario(d.get('usuario_email'))
    if not u:
        return jsonify({'error': 'No tienes acceso a Hora por Hora'}), 403
    fecha = d.get('fecha') or ''
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', fecha):
        return jsonify({'error': 'Fecha inválida'}), 400
    turno = _qr_limpio(d.get('turno'), 5)
    maquina = _qr_limpio(d.get('maquina_id'), 40)
    hora = _qr_limpio(d.get('hora'), 20)
    if not (turno and maquina and hora):
        return jsonify({'error': 'Falta turno, máquina u hora'}), 400
    fila = {
        'fecha': fecha, 'turno': turno, 'maquina_id': maquina, 'hora': hora,
        'maquina_nombre': _qr_limpio(d.get('maquina_nombre'), 80),
        'numero_parte': _qr_limpio(d.get('numero_parte'), 60),
        'comentario': _qr_limpio(d.get('comentario'), 500),
        'operador_linea': _qr_limpio(d.get('operador_linea'), 80),
        'operador_email': u['email'], 'operador_nombre': u['nombre'],
        'actualizado': datetime.datetime.utcnow().isoformat() + 'Z',
    }
    # Produccion y scrap se capturan por separado: solo se escribe lo que viene,
    # para que guardar uno no borre el otro (el upsert actualiza solo estas columnas).
    if 'real' in d or 'meta' in d:
        fila['meta'] = _hxh_entero(d.get('meta'))
        fila['real'] = _hxh_entero(d.get('real'))
    if isinstance(d.get('scrap_detalle'), dict):
        detalle = {}
        for cod, cant in d['scrap_detalle'].items():
            cod, cant = _qr_limpio(cod, 10), _hxh_entero(cant)
            if cod and cant:
                detalle[cod] = cant
        fila['scrap_detalle'] = detalle
        fila['scrap'] = sum(detalle.values())
    elif 'scrap' in d:
        fila['scrap'] = _hxh_entero(d.get('scrap'))
    # Paros por hora: {codigo: minutos}; se guardan en causa (JSON) y la suma en paro_min
    if isinstance(d.get('paro_detalle'), dict):
        detalle = {}
        for cod, mins in d['paro_detalle'].items():
            cod, mins = _qr_limpio(cod, 10), min(_hxh_entero(mins), 60)
            if cod and mins:
                detalle[cod] = mins
        fila['paro_min'] = min(sum(detalle.values()), 60)
        fila['causa'] = json.dumps(detalle) if detalle else ''
    else:
        if 'paro_min' in d:
            fila['paro_min'] = min(_hxh_entero(d.get('paro_min')), 60)
        if 'causa' in d:
            fila['causa'] = _qr_limpio(d.get('causa'), 200)
    if 'comentario' not in d:
        fila.pop('comentario')
    if 'meta_h' in d:
        fila['meta_h'] = round(max(0.0, min(float(d.get('meta_h') or 0), 1e7)), 2) if str(d.get('meta_h') or '0').replace('.', '', 1).isdigit() else 0
    try:
        rows = sb.insert('produccion_hora', fila, upsert=True, on_conflict='fecha,turno,maquina_id,hora')
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        print(f'[hxh] error al guardar: {detalle}')
        return jsonify({'error': 'No se pudo guardar: ' + detalle}), 500
    return jsonify({'ok': True, 'registro': rows[0] if rows else None})


@app.route('/api/hxh/pareto', methods=['GET'])
def hxh_pareto():
    """Scrap por codigo NG en un rango de fechas (para la grafica de Pareto)."""
    if not _hxh_usuario(request.headers.get('X-Usuario-Email')):
        return jsonify({'error': 'No tienes acceso a Hora por Hora'}), 403
    desde, hasta = request.args.get('desde') or '', request.args.get('hasta') or ''
    if not (re.match(r'^\d{4}-\d{2}-\d{2}$', desde) and re.match(r'^\d{4}-\d{2}-\d{2}$', hasta)) or desde > hasta:
        return jsonify({'error': 'Rango de fechas inválido'}), 400
    if (datetime.date.fromisoformat(hasta) - datetime.date.fromisoformat(desde)).days > 366:
        return jsonify({'error': 'El rango máximo es de un año'}), 400
    filtros = {'and': '(fecha.gte.' + desde + ',fecha.lte.' + hasta + ',scrap.gt.0)',
               'select': 'maquina_id,numero_parte,scrap,scrap_detalle', 'order': 'fecha.asc'}
    turno = _qr_limpio(request.args.get('turno'), 5)
    if turno:
        filtros['turno'] = 'eq.' + turno
    area_f = request.args.get('area') or ''
    maq_f = {m.strip() for m in (request.args.get('maquinas') or '').split(',') if m.strip()}
    filas, offset = [], 0
    try:
        while True:
            lote = sb.select('produccion_hora', limit=1000, offset=offset, **filtros)
            filas += lote
            if len(lote) < 1000:
                break
            offset += 1000
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        return jsonify({'error': 'No se pudieron leer los datos: ' + detalle}), 500
    cat = _hxh_catalogo_base()
    _hxh_aplicar_productos(cat, _hxh_metas_guardadas())
    costo = {(c['estacion'], c['descripcion']): float(c.get('costo') or 0) for c in cat['catalogo']}
    costo_modelo = {}
    for c in cat['catalogo']:
        if float(c.get('costo') or 0) and c['descripcion'] not in costo_modelo:
            costo_modelo[c['descripcion']] = float(c['costo'])
    todos = set(cat.get('estaciones_todos_modelos') or [])
    nombres = {}
    for area, lista in (cat.get('defectos') or {}).items() if isinstance(cat.get('defectos'), dict) else []:
        for d in lista:
            nombres[(area, d['codigo'])] = d['nombre']
    area_est, ren = cat.get('area_estacion') or {}, _hxh_renombres()
    res, sin_codigo = {}, 0
    for r in filas:
        est = _hxh_mid_nuevo(r['maquina_id'], ren).split('#')[0]
        area = area_est.get(est) or ('termoformado' if re.search(r'^TERMO|TERMOFORMADO$', est) else 'conversion')
        if area_f and area != area_f:
            continue
        if maq_f and est not in maq_f:
            continue
        cpz = costo.get((est, r.get('numero_parte') or '')) or (costo_modelo.get(r.get('numero_parte') or '', 0) if est in todos else 0)
        det = r.get('scrap_detalle') or {}
        suma = 0
        for cod, n in det.items():
            n = int(n or 0)
            suma += n
            t = res.setdefault((area, cod), {'area': area, 'codigo': cod, 'nombre': nombres.get((area, cod), ''), 'piezas': 0, 'costo': 0.0})
            t['piezas'] += n
            t['costo'] += n * cpz
        sin_codigo += max(0, int(r.get('scrap') or 0) - suma)
    lista = sorted(res.values(), key=lambda x: -x['piezas'])
    for x in lista:
        x['costo'] = round(x['costo'], 2)
    return jsonify({'codigos': lista, 'sin_codigo': sin_codigo})


@app.route('/api/hxh/pareto-produccion', methods=['GET'])
def hxh_pareto_produccion():
    """Piezas perdidas contra la meta (suma por hora de meta - real cuando no se llega), por estacion o modelo."""
    if not _hxh_usuario(request.headers.get('X-Usuario-Email')):
        return jsonify({'error': 'No tienes acceso a Hora por Hora'}), 403
    desde, hasta = request.args.get('desde') or '', request.args.get('hasta') or ''
    if not (re.match(r'^\d{4}-\d{2}-\d{2}$', desde) and re.match(r'^\d{4}-\d{2}-\d{2}$', hasta)) or desde > hasta:
        return jsonify({'error': 'Rango de fechas inválido'}), 400
    if (datetime.date.fromisoformat(hasta) - datetime.date.fromisoformat(desde)).days > 366:
        return jsonify({'error': 'El rango máximo es de un año'}), 400
    filtros = {'and': '(fecha.gte.' + desde + ',fecha.lte.' + hasta + ')', 'hora': 'neq.fila',
               'select': 'maquina_id,numero_parte,meta,real,scrap,paro_min,meta_h', 'order': 'fecha.asc'}
    turno = _qr_limpio(request.args.get('turno'), 5)
    if turno:
        filtros['turno'] = 'eq.' + turno
    por = 'modelo' if request.args.get('por') == 'modelo' else 'estacion'
    area_f = request.args.get('area') or ''
    maq_f = {m.strip() for m in (request.args.get('maquinas') or '').split(',') if m.strip()}
    filas, offset = [], 0
    try:
        while True:
            lote = sb.select('produccion_hora', limit=1000, offset=offset, **filtros)
            filas += lote
            if len(lote) < 1000:
                break
            offset += 1000
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        return jsonify({'error': 'No se pudieron leer los datos: ' + detalle}), 500
    cat = _hxh_catalogo_base()
    area_est, ren = cat.get('area_estacion') or {}, _hxh_renombres()
    res = {}
    for r in filas:
        est = _hxh_mid_nuevo(r['maquina_id'], ren).split('#')[0]
        area = area_est.get(est) or ('termoformado' if re.search(r'^TERMO|TERMOFORMADO$', est) else 'conversion')
        if area_f and area != area_f:
            continue
        if maq_f and est not in maq_f:
            continue
        meta, real = int(r.get('meta') or 0), int(r.get('real') or 0)
        if not meta:
            continue
        k = est if por == 'estacion' else (r.get('numero_parte') or '(sin modelo)')
        t = res.setdefault(k, {'nombre': k, 'area': area, 'meta': 0, 'real': 0, 'perdidas': 0, 'horas': 0, 'horas_meta': 0,
                               'scrap': 0, 'min_plan': 0.0, 'min_paro': 0.0, 'ideal_op': 0.0})
        t['meta'] += meta
        t['real'] += real
        # OEE: minutos planeados de la hora = meta / (Meta/h) x 60
        mh = float(r.get('meta_h') or 0)
        mins = meta / mh * 60 if mh else 0
        paro = min(float(r.get('paro_min') or 0), mins)
        t['scrap'] += int(r.get('scrap') or 0)
        t['min_plan'] += mins
        t['min_paro'] += paro
        t['ideal_op'] += mh * (mins - paro) / 60
        t['perdidas'] += max(0, meta - real)
        t['horas'] += 1
        t['horas_meta'] += 1 if real >= meta else 0
    return jsonify({'items': sorted(res.values(), key=lambda x: -x['perdidas'])})


@app.route('/api/hxh/excel', methods=['GET'])
def hxh_excel():
    """Reporte de Hora por Hora en Excel con graficas: resumen por dia, por estacion,
    detalle por hora y scrap por codigo (Pareto)."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.utils import get_column_letter
    email = request.headers.get('X-Usuario-Email')
    if not _hxh_usuario(email):
        return jsonify({'error': 'No tienes acceso a Hora por Hora'}), 403
    desde, hasta = request.args.get('desde') or '', request.args.get('hasta') or ''
    if not (re.match(r'^\d{4}-\d{2}-\d{2}$', desde) and re.match(r'^\d{4}-\d{2}-\d{2}$', hasta)) or desde > hasta:
        return jsonify({'error': 'Rango de fechas inválido'}), 400
    if (datetime.date.fromisoformat(hasta) - datetime.date.fromisoformat(desde)).days > 92:
        return jsonify({'error': 'El rango máximo es de 3 meses'}), 400
    turno = _qr_limpio(request.args.get('turno'), 5)
    filtros = {'and': '(fecha.gte.' + desde + ',fecha.lte.' + hasta + ')', 'order': 'fecha.asc,turno.asc,maquina_id.asc,hora.asc'}
    if turno:
        filtros['turno'] = 'eq.' + turno
    filas, offset = [], 0
    try:
        while True:
            lote = sb.select('produccion_hora', limit=1000, offset=offset, **filtros)
            filas += lote
            if len(lote) < 1000:
                break
            offset += 1000
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        return jsonify({'error': 'No se pudieron leer los datos: ' + detalle}), 500

    cat = _hxh_catalogo_base()
    guardadas = _hxh_metas_guardadas()
    _hxh_aplicar_productos(cat, guardadas)
    costo = {(c['estacion'], c['descripcion']): float(c.get('costo') or 0) for c in cat['catalogo']}
    # Prensas y mesas: si el modelo no tiene costo ahi, el de su maquina de origen
    costo_modelo = {}
    for c in cat['catalogo']:
        if float(c.get('costo') or 0) and c['descripcion'] not in costo_modelo:
            costo_modelo[c['descripcion']] = float(c['costo'])
    for est in cat.get('estaciones_todos_modelos') or []:
        for desc, v in costo_modelo.items():
            if not costo.get((est, desc)):
                costo[(est, desc)] = v
    meta_scrap = float(guardadas.get('meta_scrap_pct', cat.get('meta_scrap_pct', 3)))
    defectos = {}
    for area, lista in (cat.get('defectos') or {}).items() if isinstance(cat.get('defectos'), dict) else []:
        for d in lista:
            defectos[(area, d['codigo'])] = d['nombre']
    area_est = cat.get('area_estacion') or {}
    franjas = ['8-9', '9-10', '10-11', '11-12', '12-1', '1-2', '2-3', '3-4', '4-5', '5-5:30']

    # Agrupar: renglon = fecha + turno + maquina_id (con modelo)
    grupos = {}
    ren = _hxh_renombres()
    area_f = request.args.get('area') or ''
    for r in filas:
        k = (r['fecha'], r['turno'], _hxh_mid_nuevo(r['maquina_id'], ren))
        if area_f:
            est_r = k[2].split('#')[0]
            if (area_est.get(est_r) or ('termoformado' if re.search(r'^TERMO|TERMOFORMADO$', est_r) else 'conversion')) != area_f:
                continue
        g = grupos.setdefault(k, {'desc': '', 'op': '', 'coment': '', 'meta_h': 0, 'horas': {}, 'scrap': {}, 'det': {}})
        if r['hora'] == 'fila':
            g['coment'] = r.get('comentario') or ''
            g['desc'] = r.get('numero_parte') or g['desc']
            g['op'] = r.get('operador_linea') or g['op']
            g['meta_h'] = r.get('meta_h') or g['meta_h']
            continue
        g['desc'] = g['desc'] or r.get('numero_parte') or ''
        g['op'] = g['op'] or r.get('operador_linea') or ''
        g['meta_h'] = g['meta_h'] or r.get('meta_h') or 0
        g['horas'][r['hora']] = (int(r.get('real') or 0), int(r.get('meta') or 0))
        if r.get('scrap'):
            g['scrap'][r['hora']] = int(r['scrap'])
            g['det'][r['hora']] = r.get('scrap_detalle') or {}

    VERDE, AZUL = '1F5C2E', '102A43'
    blanco = Font(bold=True, color='FFFFFF')
    borde = Border(bottom=Side(style='thin', color='D9E2EC'))
    wb = openpyxl.Workbook()

    def hoja(ws, titulo, heads, anchos):
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(heads))
        c = ws.cell(row=1, column=1, value=titulo)
        c.font = Font(bold=True, size=14, color='FFFFFF')
        c.fill = PatternFill('solid', fgColor=VERDE)
        c.alignment = Alignment(horizontal='center', vertical='center')
        ws.row_dimensions[1].height = 24
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(heads))
        ws.cell(row=2, column=1, value='Del ' + desde + ' al ' + hasta + ('' if not turno else ' · Turno ' + turno)).font = Font(italic=True, color='5B6560')
        for i, h in enumerate(heads, 1):
            c = ws.cell(row=4, column=i, value=h)
            c.font = blanco
            c.fill = PatternFill('solid', fgColor=AZUL)
            c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        for i, w in enumerate(anchos, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = 'A5'

    def pct(ws, row, col, valor, meta=None, menor_mejor=False):
        c = ws.cell(row=row, column=col, value=valor)
        c.number_format = '0.0%'
        if valor is not None and meta is not None:
            bien = valor <= meta if menor_mejor else valor >= meta
            c.font = Font(bold=True, color='2E7D32' if bien else 'C62828')
        return c

    # ---- Totales por renglon
    tot_dia, tot_est, tot_cod = {}, {}, {}
    detalle = []
    for (fecha, tno, mid), g in sorted(grupos.items()):
        est = mid.split('#')[0]
        modelo = int(mid.split('#')[1]) if '#' in mid else 1
        real = sum(v[0] for v in g['horas'].values())
        meta = sum(v[1] for v in g['horas'].values())
        scrap = sum(g['scrap'].values())
        cst = scrap * costo.get((est, g['desc']), 0)
        if not g['horas'] and not scrap:
            continue
        detalle.append((fecha, tno, est, modelo, g, real, meta, scrap, cst))
        for k, dic in ((fecha, tot_dia), (est, tot_est)):
            t = dic.setdefault(k, [0, 0, 0, 0.0])
            t[0] += meta; t[1] += real; t[2] += scrap; t[3] += cst
        area = area_est.get(est) or ('termoformado' if re.search(r'^TERMO|TERMOFORMADO$', est) else 'conversion')
        for det in g['det'].values():
            for cod, n in det.items():
                nombre = defectos.get((area, cod), '')
                t = tot_cod.setdefault((area, cod), [nombre, 0, 0.0])
                t[1] += int(n); t[2] += int(n) * costo.get((est, g['desc']), 0)

    # ---- Hoja Resumen por dia
    ws = wb.active
    ws.title = 'Resumen'
    hoja(ws, 'Hora por Hora · Resumen por día', ['Fecha', 'Meta', 'Real', '% Cumpl.', 'Scrap (pzas NG)', '% Scrap', 'Meta scrap', 'Costo scrap (MXN)'],
         [12, 12, 12, 11, 14, 10, 11, 18])
    fila = 5
    for fecha in sorted(tot_dia):
        m, r, sc, cs = tot_dia[fecha]
        ws.cell(row=fila, column=1, value=fecha)
        ws.cell(row=fila, column=2, value=m).number_format = '#,##0'
        ws.cell(row=fila, column=3, value=r).number_format = '#,##0'
        pct(ws, fila, 4, (r / m) if m else None, 1)
        ws.cell(row=fila, column=5, value=sc).number_format = '#,##0'
        pct(ws, fila, 6, (sc / (r + sc)) if (r + sc) else 0, meta_scrap / 100, True)
        pct(ws, fila, 7, meta_scrap / 100)
        ws.cell(row=fila, column=8, value=round(cs, 2)).number_format = '"$"#,##0.00'
        for c in range(1, 9):
            ws.cell(row=fila, column=c).border = borde
        fila += 1
    ultima = fila - 1
    if ultima >= 5:
        T = [sum(tot_dia[f][i] for f in tot_dia) for i in range(4)]
        ws.cell(row=fila, column=1, value='TOTAL').font = Font(bold=True)
        ws.cell(row=fila, column=2, value=T[0]).number_format = '#,##0'
        ws.cell(row=fila, column=3, value=T[1]).number_format = '#,##0'
        pct(ws, fila, 4, (T[1] / T[0]) if T[0] else None, 1)
        ws.cell(row=fila, column=5, value=T[2]).number_format = '#,##0'
        pct(ws, fila, 6, (T[2] / (T[1] + T[2])) if (T[1] + T[2]) else 0, meta_scrap / 100, True)
        pct(ws, fila, 7, meta_scrap / 100)
        ws.cell(row=fila, column=8, value=round(T[3], 2)).number_format = '"$"#,##0.00'
        for c in range(1, 9):
            ws.cell(row=fila, column=c).font = Font(bold=True)
        ch = BarChart(); ch.type = 'col'; ch.title = 'Meta vs Real por día'; ch.y_axis.title = 'Piezas'
        ch.add_data(Reference(ws, min_col=2, max_col=3, min_row=4, max_row=ultima), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=1, min_row=5, max_row=ultima))
        ch.height, ch.width = 8, 18
        ws.add_chart(ch, 'J4')
        lc = LineChart(); lc.title = '% Scrap vs meta'; lc.y_axis.number_format = '0%'
        lc.add_data(Reference(ws, min_col=6, max_col=7, min_row=4, max_row=ultima), titles_from_data=True)
        lc.set_categories(Reference(ws, min_col=1, min_row=5, max_row=ultima))
        for serie in lc.series:
            serie.smooth = False
        lc.height, lc.width = 8, 18
        ws.add_chart(lc, 'J21')
    else:
        ws.cell(row=5, column=1, value='Sin datos en este rango')

    # ---- Hoja por estacion
    ws = wb.create_sheet('Por estación')
    hoja(ws, 'Hora por Hora · Por estación', ['Estación', 'Meta', 'Real', '% Cumpl.', 'Scrap (pzas NG)', '% Scrap', 'Costo scrap (MXN)'],
         [20, 12, 12, 11, 14, 10, 18])
    fila = 5
    for est in sorted(tot_est, key=lambda e: -tot_est[e][1]):
        m, r, sc, cs = tot_est[est]
        ws.cell(row=fila, column=1, value=est)
        ws.cell(row=fila, column=2, value=m).number_format = '#,##0'
        ws.cell(row=fila, column=3, value=r).number_format = '#,##0'
        pct(ws, fila, 4, (r / m) if m else None, 1)
        ws.cell(row=fila, column=5, value=sc).number_format = '#,##0'
        pct(ws, fila, 6, (sc / (r + sc)) if (r + sc) else 0, meta_scrap / 100, True)
        ws.cell(row=fila, column=7, value=round(cs, 2)).number_format = '"$"#,##0.00'
        fila += 1
    ultima = fila - 1
    if ultima >= 5:
        ch = BarChart(); ch.type = 'bar'; ch.title = '% Cumplimiento por estación'; ch.x_axis.number_format = '0%'
        ch.add_data(Reference(ws, min_col=4, min_row=4, max_row=ultima), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=1, min_row=5, max_row=ultima))
        ch.legend = None; ch.height, ch.width = 9, 16
        ws.add_chart(ch, 'I4')
        ch = BarChart(); ch.type = 'bar'; ch.title = 'Costo de scrap por estación (MXN)'
        ch.add_data(Reference(ws, min_col=7, min_row=4, max_row=ultima), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=1, min_row=5, max_row=ultima))
        ch.legend = None; ch.height, ch.width = 9, 16
        ws.add_chart(ch, 'I23')

    # ---- Hoja Pareto de scrap por codigo
    ws = wb.create_sheet('Scrap por código')
    hoja(ws, 'Hora por Hora · Scrap por código (Pareto)', ['Área', 'Código', 'Defecto', 'Piezas NG', '% del total', '% acumulado', 'Costo (MXN)'],
         [14, 9, 32, 11, 11, 12, 16])
    total_ng = sum(v[1] for v in tot_cod.values()) or 1
    fila, acum = 5, 0
    for (area, cod), (nombre, n, cs) in sorted(tot_cod.items(), key=lambda x: -x[1][1]):
        acum += n
        ws.cell(row=fila, column=1, value='Termoformado' if area == 'termoformado' else 'Conversión')
        ws.cell(row=fila, column=2, value=cod)
        ws.cell(row=fila, column=3, value=nombre)
        ws.cell(row=fila, column=4, value=n).number_format = '#,##0'
        ws.cell(row=fila, column=5, value=n / total_ng).number_format = '0.0%'
        ws.cell(row=fila, column=6, value=acum / total_ng).number_format = '0.0%'
        ws.cell(row=fila, column=7, value=round(cs, 2)).number_format = '"$"#,##0.00'
        fila += 1
    ultima = fila - 1
    if ultima >= 5:
        ch = BarChart(); ch.type = 'col'; ch.title = 'Pareto de scrap'; ch.y_axis.title = 'Piezas NG'
        ch.add_data(Reference(ws, min_col=4, min_row=4, max_row=ultima), titles_from_data=True)
        ch.set_categories(Reference(ws, min_col=3, min_row=5, max_row=ultima))
        lc = LineChart()
        lc.add_data(Reference(ws, min_col=6, min_row=4, max_row=ultima), titles_from_data=True)
        lc.y_axis.axId = 200; lc.y_axis.number_format = '0%'; lc.y_axis.title = '% acumulado'; lc.y_axis.crosses = 'max'
        lc.y_axis.scaling.min, lc.y_axis.scaling.max = 0, 1
        for serie in lc.series:
            serie.smooth = False
        ch += lc
        ch.height, ch.width = 10, 22
        ws.add_chart(ch, 'I4')

    # ---- Hoja Detalle por hora
    ws = wb.create_sheet('Detalle')
    heads = ['Fecha', 'Turno', 'Estación', 'Modelo', 'Descripción', 'Operador', 'Meta/h'] + franjas + ['Meta', 'Real', '% Cumpl.', 'Scrap', '% Scrap', 'Costo scrap (MXN)', 'Comentarios']
    hoja(ws, 'Hora por Hora · Detalle por hora', heads, [11, 6, 16, 7, 34, 18, 8] + [7] * len(franjas) + [9, 9, 9, 8, 8, 14, 34])
    fila = 5
    ok_fill, no_fill = PatternFill('solid', fgColor='D3F9D8'), PatternFill('solid', fgColor='FFE3E3')
    for fecha, tno, est, modelo, g, real, meta, scrap, cst in detalle:
        vals = [fecha, tno, est, modelo, g['desc'], g['op'], round(float(g['meta_h'] or 0), 1)]
        for i, v in enumerate(vals, 1):
            ws.cell(row=fila, column=i, value=v)
        for j, fr in enumerate(franjas):
            if fr in g['horas']:
                rv, mv = g['horas'][fr]
                c = ws.cell(row=fila, column=8 + j, value=rv)
                if mv:
                    c.fill = ok_fill if rv >= mv else no_fill
        col = 8 + len(franjas)
        ws.cell(row=fila, column=col, value=meta).number_format = '#,##0'
        ws.cell(row=fila, column=col + 1, value=real).number_format = '#,##0'
        pct(ws, fila, col + 2, (real / meta) if meta else None, 1)
        ws.cell(row=fila, column=col + 3, value=scrap)
        pct(ws, fila, col + 4, (scrap / (real + scrap)) if (real + scrap) else 0, meta_scrap / 100, True)
        ws.cell(row=fila, column=col + 5, value=round(cst, 2)).number_format = '"$"#,##0.00'
        ws.cell(row=fila, column=col + 6, value=g['coment'])
        fila += 1
    ws.auto_filter.ref = 'A4:' + get_column_letter(len(heads)) + str(max(fila - 1, 4))

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    return send_file(bio, as_attachment=True, download_name='hora_por_hora_' + desde + '_a_' + hasta + '.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@app.route('/api/hxh/borrar', methods=['POST'])
def hxh_borrar():
    """Borra la captura de una hora (produccion y scrap) para corregirla o pasarla a otro modelo."""
    d = request.json or {}
    if not _hxh_usuario(d.get('usuario_email')):
        return jsonify({'error': 'No tienes acceso a Hora por Hora'}), 403
    fecha = d.get('fecha') or ''
    turno, maquina, hora = _qr_limpio(d.get('turno'), 5), _qr_limpio(d.get('maquina_id'), 40), _qr_limpio(d.get('hora'), 20)
    if not re.match(r'^\d{4}-\d{2}-\d{2}$', fecha) or not (turno and maquina and hora) or hora == 'fila':
        return jsonify({'error': 'Datos inválidos'}), 400
    # hora 'todo': borra el renglon completo de la estacion en ese turno
    # (todas las horas, scrap, paros, modelo, operador y comentario)
    filtros = {'fecha': 'eq.' + fecha, 'turno': 'eq.' + turno, 'maquina_id': 'eq.' + maquina}
    if hora != 'todo':
        filtros['hora'] = 'eq.' + hora
    try:
        sb.delete('produccion_hora', return_rows=False, **filtros)
    except requests.HTTPError as e:
        detalle = e.response.text[:300] if e.response is not None else str(e)
        return jsonify({'error': 'No se pudo borrar: ' + detalle}), 500
    return jsonify({'ok': True})


@app.route('/api/qr/registros/duplicado', methods=['POST'])
def qr_buscar_duplicado():
    """Registro anterior con el mismo QR o el mismo correo (para avisar, no bloquea)."""
    d = request.json or {}
    if not _qr_usuario(d.get('usuario_email')):
        return jsonify({'error': 'No tienes acceso a Información QR'}), 403
    contenido = _qr_limpio(d.get('contenido'), 4000)
    correo = limpiar_email(d.get('correo'))
    previos = []
    try:
        if contenido:
            previos += sb.select('qr_registros', select='id,fecha,usuario_nombre,datos', order='fecha.desc', limit=1,
                                 contenido='eq.' + contenido)
        if correo:
            previos += sb.select('qr_registros', select='id,fecha,usuario_nombre,datos', order='fecha.desc', limit=1,
                                 datos='cs.' + json.dumps([{'v': correo}]))
    except requests.HTTPError as e:
        print(f'[qr] error al buscar duplicado: {e}')
        return jsonify({'previo': None})
    if not previos:
        return jsonify({'previo': None})
    p = max(previos, key=lambda r: r.get('fecha') or '')
    enviada = any(c.get('k') == 'Presentación' and str(c.get('v', '')).startswith('Enviada') for c in (p.get('datos') or []))
    return jsonify({'previo': {'fecha_mx': _inv_fecha_mx(p.get('fecha')), 'usuario_nombre': p.get('usuario_nombre') or '',
                               'presentacion_enviada': enviada}})


# ─── Registro libre (sin sesion) desde el QR del stand: /registro ──────────
# El visitante deja sus datos, se guarda en qr_registros como "Autoregistro"
# y se le manda la presentacion. Limite por IP para evitar abuso.
_REGISTRO_INTENTOS = {}


@app.route('/registro')
def registro_publico():
    return send_file('registro.html', mimetype='text/html', max_age=0)


@app.route('/registro/presentacion.pdf')
def registro_presentacion():
    return send_file(QR_ARCHIVO_PRESENTACION, mimetype='application/pdf', as_attachment=True,
                     download_name='Presentacion_AD-PACK.pdf')


@app.route('/api/registro', methods=['POST'])
def registro_guardar():
    d = request.json or {}
    if d.get('sitio'):                      # campo trampa: solo lo llenan bots
        return jsonify({'ok': True, 'correo_enviado': False})
    ip = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
    ahora = datetime.datetime.utcnow()
    recientes = [t for t in _REGISTRO_INTENTOS.get(ip, []) if (ahora - t).total_seconds() < 600]
    if len(recientes) >= 5:
        return jsonify({'error': 'Demasiados registros desde este dispositivo. Intenta en unos minutos.'}), 429
    _REGISTRO_INTENTOS[ip] = recientes + [ahora]
    nombre = _qr_limpio(d.get('nombre'), 120)
    empresa = _qr_limpio(d.get('empresa'), 120)
    correo = limpiar_email(d.get('correo'))
    interes = _qr_limpio(d.get('interes'), 120)
    if not (nombre and empresa and correo and interes):
        return jsonify({'error': 'Completa nombre, empresa, correo e interés'}), 400
    datos = [{'k': 'Nombre', 'v': nombre}, {'k': 'Empresa', 'v': empresa}]
    for k, campo, maximo in (('Puesto', 'puesto', 120), ('Teléfono', 'telefono', 40)):
        v = _qr_limpio(d.get(campo), maximo)
        if v:
            datos.append({'k': k, 'v': v})
    datos.append({'k': 'Correo', 'v': correo})
    comentario = _qr_limpio(d.get('comentario'), 800)
    motivo = interes + (' — ' + comentario if comentario else '')
    fila = {'contenido': 'Autoregistro: ' + nombre + ' <' + correo + '>', 'datos': datos, 'motivo': motivo,
            'usuario_email': '', 'usuario_nombre': 'Autoregistro (QR del stand)'}
    try:
        rows = sb.insert('qr_registros', fila)
    except requests.HTTPError as e:
        print(f'[registro] error al guardar: {e}')
        return jsonify({'error': 'No se pudo guardar. Intenta de nuevo.'}), 500
    enviado = False
    if rows:
        enviado, error = _qr_enviar_presentacion(rows[0], {'nombre': 'Equipo AD-PACK', 'email': None})
    return jsonify({'ok': True, 'correo_enviado': bool(enviado)})


@app.route('/api/qr/registros/excel', methods=['GET'])
def qr_registros_excel():
    if not _qr_usuario(request.headers.get('X-Usuario-Email')):
        return jsonify({'error': 'No tienes acceso a Información QR'}), 403
    regs = _qr_buscar(request.args.get('desde'), request.args.get('hasta'))

    def celda(valor):
        # Un QR que empieza con '=' no debe ejecutarse como formula en Excel
        return "'" + valor if valor.startswith('=') else valor

    # Una columna por cada campo distinto que traigan los QR del periodo
    claves = []
    for r in regs:
        for c in r.get('datos') or []:
            if c['k'] not in claves:
                claves.append(c['k'])
    filas = []
    for r in regs:
        valores = {}
        for c in r.get('datos') or []:
            valores[c['k']] = (valores[c['k']] + ', ' + c['v']) if c['k'] in valores else c['v']
        filas.append([r['fecha_mx']] + [celda(valores.get(k, '')) for k in claves] +
                     [celda(r.get('motivo') or ''), r.get('usuario_nombre') or ''])
    buf = _inv_excel('Información QR', ['FECHA'] + [k.upper() for k in claves] + ['MOTIVO', 'REGISTRÓ'],
                     filas, [16] + [28] * len(claves) + [45, 24])
    return send_file(buf, as_attachment=True, download_name=f"Informacion_QR_{ahora_mx().strftime('%Y-%m-%d')}.xlsx",
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


# =======================================================================
# Cola de impresion Zebra (cualquier dispositivo -> servidor -> Pi -> Zebra)
# El navegador manda el ZPL aqui (mismo dominio, HTTPS, sin IP) y el agente
# de la Pi (scripts/zebra_agente.py) consulta la cola cada ~2 s y lo imprime.
# La cola vive en memoria: si el servidor se reinicia se pierden los
# trabajos pendientes (no los ya impresos).
# =======================================================================
import threading as _zb_threading
import time as _zb_time

_zb_lock = _zb_threading.Lock()
_zb_trabajos = {}          # id -> dict
_zb_siguiente_id = [1]
_zb_ultimo_poll = [0.0]    # epoch del ultimo contacto de la Pi
ZEBRA_TOKEN = os.environ.get('ZEBRA_TOKEN', '')


def _zb_token_ok():
    if not ZEBRA_TOKEN:
        return True
    return request.headers.get('X-Zebra-Token', '') == ZEBRA_TOKEN


def _zb_limpiar_viejos():
    limite = _zb_time.time() - 3600
    for tid in [t for t, v in _zb_trabajos.items() if v['creado'] < limite]:
        _zb_trabajos.pop(tid, None)


@app.route('/api/zebra/estado', methods=['GET'])
def zebra_estado():
    seg = _zb_time.time() - _zb_ultimo_poll[0]
    with _zb_lock:
        pendientes = sum(1 for v in _zb_trabajos.values() if v['estado'] == 'pendiente')
    return jsonify({'ok': True, 'pi_en_linea': seg < 15, 'segundos_desde_pi': int(seg), 'pendientes': pendientes})


_ZB_RUTA_RE = re.compile(r'^/imprimir(-[a-z0-9]+)*$')


@app.route('/api/zebra/trabajos', methods=['POST'])
def zebra_crear_trabajo():
    """Dos tipos de trabajo:
    - {zpl}: ZPL ya armado, la Pi lo manda directo a la impresora.
    - {ruta, cuerpo}: la Pi reenvia el JSON a su propio servidor local
      (ej. /imprimir-h60), que es quien arma el ZPL de esas pestañas."""
    d = request.get_json(silent=True) or {}
    zpl = d.get('zpl') or ''
    ruta = d.get('ruta') or ''
    cuerpo = d.get('cuerpo')
    if ruta:
        if not _ZB_RUTA_RE.match(ruta) or not isinstance(cuerpo, dict):
            return jsonify({'ok': False, 'error': 'Ruta de impresión inválida'}), 400
        if len(json.dumps(cuerpo)) > 500000:
            return jsonify({'ok': False, 'error': 'Trabajo demasiado grande'}), 400
        zpl = ''
    elif '^XA' not in zpl or len(zpl) > 500000:
        return jsonify({'ok': False, 'error': 'ZPL vacío o inválido'}), 400
    with _zb_lock:
        _zb_limpiar_viejos()
        tid = _zb_siguiente_id[0]
        _zb_siguiente_id[0] += 1
        _zb_trabajos[tid] = {
            'id': tid, 'zpl': zpl, 'ruta': ruta, 'cuerpo': cuerpo if ruta else None,
            'etiquetas': int(d.get('etiquetas') or 0),
            'origen': str(d.get('origen') or ruta)[:60],
            'estado': 'pendiente', 'error': '', 'respuesta': None, 'creado': _zb_time.time(),
        }
    return jsonify({'ok': True, 'id': tid})


@app.route('/api/zebra/trabajos/<int:tid>', methods=['GET'])
def zebra_ver_trabajo(tid):
    with _zb_lock:
        t = _zb_trabajos.get(tid)
        if not t:
            return jsonify({'ok': False, 'error': 'Trabajo no encontrado'}), 404
        return jsonify({'ok': True, 'id': tid, 'estado': t['estado'], 'error': t['error'],
                        'respuesta': t.get('respuesta')})


@app.route('/api/zebra/siguiente', methods=['GET'])
def zebra_siguiente():
    if not _zb_token_ok():
        return jsonify({'ok': False, 'error': 'token'}), 403
    _zb_ultimo_poll[0] = _zb_time.time()
    with _zb_lock:
        # un trabajo "enviado" que no se confirmo en 60 s se vuelve a ofrecer
        for v in _zb_trabajos.values():
            if v['estado'] == 'enviado' and _zb_time.time() - v.get('enviado_en', 0) > 60:
                v['estado'] = 'pendiente'
        pend = sorted((v for v in _zb_trabajos.values() if v['estado'] == 'pendiente'), key=lambda v: v['id'])
        if not pend:
            return ('', 204)
        t = pend[0]
        t['estado'] = 'enviado'
        t['enviado_en'] = _zb_time.time()
        if t.get('ruta'):
            return jsonify({'id': t['id'], 'ruta': t['ruta'], 'cuerpo': t['cuerpo']})
        return jsonify({'id': t['id'], 'zpl': t['zpl']})


@app.route('/api/zebra/trabajos/<int:tid>/resultado', methods=['POST'])
def zebra_resultado(tid):
    if not _zb_token_ok():
        return jsonify({'ok': False, 'error': 'token'}), 403
    d = request.get_json(silent=True) or {}
    with _zb_lock:
        t = _zb_trabajos.get(tid)
        if not t:
            return jsonify({'ok': False}), 404
        t['estado'] = 'impreso' if d.get('ok') else 'error'
        t['error'] = str(d.get('error') or '')[:300]
        t['respuesta'] = d.get('respuesta') if isinstance(d.get('respuesta'), dict) else None
        t['zpl'] = ''  # ya no hace falta guardarlo
        t['cuerpo'] = None
    return jsonify({'ok': True})


# ============================================================
#  ALTA DE NUEVOS MATERIALES (formato Anexo 1)
#  Tabla altas_producto (schema_altas_producto.sql).
#  Ruta A (Termoformado / Conversion): Direccion -> Proyectos -> Costos -> Compras -> Almacen
#  Ruta B (Comercializacion):          Ventas -> Direccion -> Compras -> Almacen
#  El firmante de cada departamento se fija en Ajustes (email_alta_<depto>), con alterno.
# ============================================================
ALTA_DEPTOS = [
    ('ventas', 'Ventas / S. Cliente'), ('direccion', 'Dirección'), ('proyectos', 'Proyectos'),
    ('costos', 'Costos'), ('compras', 'Compras'), ('almacen', 'Almacén'),
]
ALTA_NOMBRE = dict(ALTA_DEPTOS)
# Firmante en paralelo: puede firmar ese paso en lugar del titular (basta con una de las dos firmas)
ALTA_PARALELO = {'direccion': ('direccion2', 'Gabriela Herrera')}
ALTA_RUTAS = {
    'A': ['direccion', 'proyectos', 'costos', 'compras', 'almacen'],
    'B': ['ventas', 'direccion', 'compras', 'almacen'],
    'C': ['costos', 'almacen'],  # Subproducto interno (cualquier planta)
}
ALTA_OPC = {
    'planta': ('Comercialización', 'Termoformado', 'Conversión'),
    'tipo_alta': ('Nuevo material', 'Cambio de Ingeniería', 'Sustitución de material'),
    'tipo_material': ('Genera stock', 'Consumo inmediato', 'Compra única'),
    'empaque': ('Pieza', 'Caja', 'Otro'),
    'uso': ('Producto a comercializar', 'Subproducto interno'),
}
# Campos que cada departamento puede llenar/corregir al firmar
ALTA_CAMPOS_DEPTO = {
    'ventas': ('precio_venta',),
    'costos': ('costo',),
    'compras': ('codigo_proveedor', 'precio_cotizado', 'costo'),
    'almacen': ('numero_parte',),
}


def _alta_ruta(planta, uso=''):
    if uso == 'Subproducto interno':
        return 'C'
    return 'B' if planta == 'Comercialización' else 'A'


def _alta_firmantes():
    rows = sb.select('ajustes', select='clave,valor', clave='like.email_alta_*')
    m = {r['clave'][len('email_alta_'):]: (r.get('valor') or '').strip().lower() for r in rows}
    claves = [k for k, _ in ALTA_DEPTOS] + [p[0] for p in ALTA_PARALELO.values()]
    return {k: m.get(k, '') for k in claves}


def _alta_siguiente(o):
    """Departamento al que le toca firmar, o None si ya termino."""
    if o.get('estado') in ('Aprobada', 'Rechazada'):
        return None
    for k in ALTA_RUTAS[o.get('ruta') or 'A']:
        if k in (o.get('omitidos') or []):
            continue
        f = (o.get('firmas') or {}).get(k)
        if not (isinstance(f, dict) and f.get('estado') == 'aprobado'):
            return k
    return None


def _alta_folio(o):
    return 'ALT-' + str(o.get('folio') or 0).zfill(4)


def _alta_link(o):
    return BASE_URL_PUBLICO + '/?alta=' + str(o.get('id'))


def _alta_avisar(o, depto):
    """Correo al firmante del departamento (y a su alterno)."""
    firmantes = _alta_firmantes()
    dest = firmantes.get(depto) or ''
    par = ALTA_PARALELO.get(depto)
    dest_par = (firmantes.get(par[0]) or '') if par else ''
    if not dest and not dest_par:
        return
    link = _alta_link(o)
    e = lambda k: html_escape(str(o.get(k) or '-'))
    cuerpo = ('<p>Tienes pendiente de firmar como <b>' + ALTA_NOMBRE[depto] + '</b> el Alta de material <b>'
              + _alta_folio(o) + '</b>.</p><p><b>Solicitó:</b> ' + e('solicitante') + '<br><b>Planta:</b> ' + e('planta')
              + '<br><b>Descripción:</b> ' + e('descripcion') + '<br><b>Marca / Modelo:</b> ' + e('marca') + ' / ' + e('modelo')
              + '<br><b>Justificación:</b> ' + e('justificacion') + '</p><p>Entra para revisarla y firmarla: <a href="'
              + link + '">' + link + '</a></p>')
    asunto = 'Alta de material ' + _alta_folio(o) + ' pendiente (' + ALTA_NOMBRE[depto] + ')'
    try:
        if dest_par and dest_par != dest:
            enviar_correo(dest_par, asunto + ' — firma en paralelo', cuerpo, nombre_remitente=o.get('solicitante') or None)
        if not dest:
            return
        enviar_correo(dest, asunto, cuerpo, nombre_remitente=o.get('solicitante') or None)
        alt = aprobadores_alternos().get(dest)
        if alt:
            enviar_correo(alt, asunto + ' — eres alterno de ' + dest, cuerpo, nombre_remitente=o.get('solicitante') or None)
    except Exception:
        pass


def _alta_avisar_solicitante(o, texto):
    dest = (o.get('solicitante_email') or '').strip()
    if not dest:
        return
    link = _alta_link(o)
    try:
        enviar_correo(dest, 'Alta de material ' + _alta_folio(o) + ' — ' + o.get('estado', ''),
                      '<p>' + texto + '</p><p><a href="' + link + '">' + link + '</a></p>')
    except Exception:
        pass


def _alta_copiar_campos(o, d, permitidos):
    """Copia los campos permitidos. El texto libre se guarda en MAYUSCULAS;
    las opciones fijas (planta, tipo, empaque, uso) se dejan tal cual para validarlas."""
    for k in permitidos:
        if k in d:
            v = str(d.get(k) or '').strip()[:500]
            o[k] = v if k in ALTA_OPC else v.upper()


def _alta_catalogo():
    """Catalogo de productos [[codigo, descripcion], ...] guardado en ajustes (clave alta_catalogo)."""
    try:
        rows = sb.select('ajustes', select='valor', clave='eq.alta_catalogo')
        return json.loads(rows[0]['valor']) if rows and rows[0].get('valor') else []
    except Exception:
        return []


def _alta_catalogo_dict():
    return {c[0]: c[1] for c in _alta_catalogo() if c}


@app.route('/api/altas/catalogo', methods=['GET'])
def alta_catalogo_get():
    return jsonify(_alta_catalogo())


@app.route('/api/altas/catalogo', methods=['POST'])
def alta_catalogo_subir():
    """Admin sube el Excel del inventario (columnas CODIGO PRODUCTO y DESCRIPCION)."""
    if not _es_admin(request.form.get('usuario')):
        return jsonify({'ok': False, 'error': 'Solo administradores'}), 403
    f = request.files.get('archivo')
    if not f:
        return jsonify({'ok': False, 'error': 'Falta el archivo'}), 400
    import openpyxl
    try:
        ws = openpyxl.load_workbook(io.BytesIO(f.read()), read_only=True, data_only=True).active
    except Exception:
        return jsonify({'ok': False, 'error': 'No se pudo leer el Excel (.xlsx)'}), 400
    col_c = col_d = None
    out, vistos = [], set()
    for fila in ws.iter_rows(values_only=True):
        celdas = [' '.join(str(v).split()).upper() if v is not None else '' for v in fila]
        if col_c is None:
            for i, v in enumerate(celdas):
                if v.startswith('CÓDIGO') or v.startswith('CODIGO'):
                    col_c = i
                elif v.startswith('DESCRIPCI'):
                    col_d = i
            if col_c is not None and col_d is None:
                col_d = col_c + 1
            continue
        cod = celdas[col_c] if col_c < len(celdas) else ''
        desc = celdas[col_d] if col_d < len(celdas) else ''
        if cod and cod not in vistos:
            vistos.add(cod)
            out.append([cod[:60], desc[:200]])
    if not out:
        return jsonify({'ok': False, 'error': 'No encontré la columna "CÓDIGO PRODUCTO" con productos'}), 400
    sb.insert('ajustes', {'clave': 'alta_catalogo', 'valor': json.dumps(out, ensure_ascii=False, separators=(',', ':'))},
              upsert=True, on_conflict='clave', return_rows=False)
    return jsonify({'ok': True, 'total': len(out)})


@app.route('/api/altas/firmantes', methods=['GET'])
def alta_get_firmantes():
    return jsonify({'firmantes': _alta_firmantes(), 'deptos': ALTA_DEPTOS, 'rutas': ALTA_RUTAS,
                    'paralelo': {k: list(v) for k, v in ALTA_PARALELO.items()}})


@app.route('/api/altas', methods=['GET'])
def alta_lista():
    try:
        rows = sb.select('altas_producto', select='data', order='folio.desc')
        out = []
        for r in rows:
            o = json.loads(r['data'])
            o['siguiente'] = _alta_siguiente(o)
            out.append(o)
        return jsonify(out)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/altas', methods=['POST'])
def alta_crear():
    d = request.json or {}
    o = {}
    _alta_copiar_campos(o, d, ('justificacion', 'planta', 'tipo_alta', 'tipo_material', 'empaque', 'empaque_otro',
                               'marca', 'modelo', 'descripcion', 'frecuencia', 'minimo', 'maximo', 'uso',
                               'codigo_proveedor', 'costo', 'precio_cotizado', 'precio_venta'))
    # Componentes del material: lineas con numero de parte y % de material del que se compone
    comps = []
    for c in (d.get('componentes') or [])[:50] if isinstance(d.get('componentes'), list) else []:
        if isinstance(c, dict):
            np_ = str(c.get('np') or '').strip().upper()[:60]
            pct_txt = str(c.get('pct') or '').strip().replace('%', '').replace(',', '.')
            if not np_ and not pct_txt:
                continue
            try:
                pct = round(float(pct_txt), 2)
            except ValueError:
                return jsonify({'ok': False, 'error': 'Porcentaje inválido en el componente ' + (np_ or '?')}), 400
            if not np_ or pct <= 0 or pct > 100:
                return jsonify({'ok': False, 'error': 'Cada componente necesita No. de parte y un % entre 0 y 100'}), 400
            comps.append({'np': np_, 'desc': '', 'pct': pct})
    if comps:
        cat = _alta_catalogo_dict()
        for c in comps:
            c['desc'] = cat.get(c['np'], '')
    if comps and abs(sum(c['pct'] for c in comps) - 100) > 0.01:
        return jsonify({'ok': False, 'error': 'Los porcentajes de los componentes deben sumar 100%'}), 400
    o['componentes'] = comps
    falta = [n for k, n in (('justificacion', 'Justificación'), ('planta', 'Planta'), ('tipo_alta', 'Tipo de alta'),
                            ('tipo_material', 'Tipo de material'), ('empaque', 'Empaque'), ('marca', 'Marca'),
                            ('descripcion', 'Descripción'), ('uso', 'Producto a comercializar / Subproducto'))
             if not o.get(k)]
    if falta:
        return jsonify({'ok': False, 'error': 'Falta: ' + ', '.join(falta)}), 400
    for k, ops in ALTA_OPC.items():
        if o.get(k) and o[k] not in ops:
            return jsonify({'ok': False, 'error': 'Valor inválido en ' + k}), 400
    if o['empaque'] == 'Otro' and not o.get('empaque_otro'):
        return jsonify({'ok': False, 'error': 'Indica el empaque/presentación "Otro"'}), 400
    quien = (d.get('solicitante_email') or '').strip().lower()
    if not quien:
        return jsonify({'ok': False, 'error': 'Tu sesión expiró'}), 401
    o['solicitante'] = (d.get('solicitante') or '').strip()
    o['solicitante_email'] = quien
    o['ruta'] = _alta_ruta(o['planta'], o.get('uso'))
    # Si la solicita Almacen, Direccion o Gabriela Herrera (Direccion en paralelo), no pasa por Ventas
    f = _alta_firmantes()
    if quien in [f.get(k) for k in ('almacen', 'direccion', 'direccion2') if f.get(k)]:
        o['omitidos'] = ['ventas']
    o['estado'] = 'En proceso'
    o['firmas'] = {}
    o['numero_parte'] = ''
    o['creado'] = datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')
    o['fecha'] = d.get('fecha') or datetime.date.today().isoformat()
    try:
        todas = sb.select('altas_producto', select='folio')
        folio = (max((r['folio'] or 0) for r in todas) if todas else 0) + 1
        o['folio'] = folio
        o['id'] = 'ALT' + str(folio).zfill(4)
        sb.insert('altas_producto', {'id': o['id'], 'folio': folio, 'data': json.dumps(o, ensure_ascii=False)},
                  return_rows=False)
    except Exception as e:
        msg = str(e)
        if '404' in msg or 'altas_producto' in msg:
            msg = 'Falta crear la tabla altas_producto en Supabase (corre schema_altas_producto.sql). Detalle: ' + msg
        return jsonify({'ok': False, 'error': msg[:400]}), 500
    _alta_avisar(o, _alta_siguiente(o))
    return jsonify({'ok': True, 'id': o['id'], 'folio': _alta_folio(o)})


@app.route('/api/alta/<aid>/firmar', methods=['POST'])
def alta_firmar(aid):
    d = request.json or {}
    depto = d.get('depto')
    estado = d.get('estado')
    comentario = (d.get('comentario') or '').strip()
    firma = d.get('firma') or {}
    if estado not in ('aprobado', 'rechazado') or not firma.get('email'):
        return jsonify({'ok': False, 'error': 'Datos inválidos'}), 400
    if estado == 'rechazado' and not comentario:
        return jsonify({'ok': False, 'error': 'Escribe el motivo del rechazo'}), 400
    rows = sb.select('altas_producto', select='data', id='eq.' + aid)
    if not rows:
        return jsonify({'ok': False, 'error': 'No encontrada'}), 404
    o = json.loads(rows[0]['data'])
    sig = _alta_siguiente(o)
    if not sig or depto != sig:
        return jsonify({'ok': False, 'error': 'No es el turno de este departamento'}), 409
    firmantes = _alta_firmantes()
    asignado = firmantes.get(depto) or ''
    par = ALTA_PARALELO.get(depto)
    asignado_par = (firmantes.get(par[0]) or '') if par else ''
    firmante = firma['email'].strip().lower()
    if not asignado and not asignado_par:
        return jsonify({'ok': False, 'error': 'Falta configurar el correo de ' + ALTA_NOMBRE[depto] + ' en Alta de material'}), 400
    firma.pop('alterno_de', None)
    firma.pop('en_paralelo', None)
    if firmante != asignado:
        if asignado and aprobadores_alternos().get(asignado) == firmante:
            firma['alterno_de'] = asignado
        elif asignado_par and firmante == asignado_par:
            firma['en_paralelo'] = par[1]
        else:
            quienes = ' o '.join([x for x in (asignado, asignado_par) if x])
            return jsonify({'ok': False, 'error': 'Solo puede firmar ' + quienes + ' (o su alterno)'}), 403
    if estado == 'aprobado':
        _alta_copiar_campos(o, d.get('campos') or {}, ALTA_CAMPOS_DEPTO.get(depto, ()))
        # El numero de parte interno lo da de alta Almacen (ultima firma, en todas las rutas)
        if depto == 'almacen' and not o.get('numero_parte'):
            return jsonify({'ok': False, 'error': 'Asigna el número de parte interno antes de aprobar'}), 400
    firma.update({'estado': estado, 'comentario': comentario,
                  'fecha_iso': datetime.datetime.utcnow().strftime('%Y-%m-%dT%H:%M:%SZ')})
    o.setdefault('firmas', {})[depto] = firma
    if estado == 'rechazado':
        o['estado'] = 'Rechazada'
    elif _alta_siguiente(o) is None:
        o['estado'] = 'Aprobada'
    sb.update('altas_producto', {'data': json.dumps(o, ensure_ascii=False)}, return_rows=False, id='eq.' + aid)
    if o['estado'] == 'Rechazada':
        _alta_avisar_solicitante(o, 'Tu alta de material fue <b>rechazada</b> por ' + ALTA_NOMBRE[depto] + ': ' + html_escape(comentario))
    elif o['estado'] == 'Aprobada':
        _alta_avisar_solicitante(o, 'Tu alta de material fue <b>aprobada</b>. Número de parte interno: <b>'
                                 + html_escape(o.get('numero_parte') or '-') + '</b>')
    else:
        _alta_avisar(o, _alta_siguiente(o))
    o['siguiente'] = _alta_siguiente(o)
    return jsonify({'ok': True, 'alta': o})


@app.route('/api/alta/<aid>/borrar', methods=['POST'])
def alta_borrar(aid):
    d = request.json or {}
    if not _es_admin(d.get('usuario')):
        return jsonify({'ok': False, 'error': 'Solo administradores'}), 403
    sb.delete('altas_producto', return_rows=False, id='eq.' + aid)
    return jsonify({'ok': True})


# Catalogo de Productos (producto terminado): rutas /api/productos en productos.py
from productos import registrar_productos
registrar_productos(app, sb)

# Calculador (PET, ...): rutas /api/calc en calculador.py
from calculador import registrar_calculador
registrar_calculador(app, sb)


if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 3000)), debug=False, threaded=True)
