"""Modulo Calculador. Primer calculador: PET (material para termoformado).

Los parametros por producto se guardan en 'ajustes' (clave calc_pet_parametros, JSON):
[{"producto": ..., "calibre": ..., "kg_rollo": ..., "piezas_rollo": ...}, ...]
El calculo (pedido y forecast semanal) se hace en el navegador.
Editar parametros: admin o permiso "calc_pet_param". Se registra desde app.py.
"""
import io, json
from flask import request, jsonify

CLAVE = 'calc_pet_parametros'

# Valores iniciales tomados de Calculadora_PET.xlsx (hoja Parametros)
PET_INICIAL = [
    ['CH ATSUMITEC', '20', 33, 115], ['TAPA ATSUMITEC', '15', 33, 160],
    ['15340', '20', 33, 200], ['15350', '20', 33, 200],
    ['TAPA 62X', '20', 55, 115], ['CH 62X', '30', 55, 115],
    ['CH 6AO', '20', 33, 200], ['CH. DAMPER', '30', 33, 95],
    ['CH 77 CAVIDADES', '35', 33, 55], ['CH 63 CAV', '30', 33, 55],
    ['TRAY C', '15', 33, 213], ['TRAY D', '15', 33, 213],
    ['TRAY A1', '20', 33, 200], ['RPY', '30', 33, 55],
    ['MOTTO 35', '35', 33, 25], ['ENDBELL PIN', '30', 33, 115],
    ['ROTOR CHICO', '35', 33, None], ['98DGA HOUSING', '35', 33, 120],
    ['ROTOR GRANDE', '40', 33, 120],
]


def _num(v):
    try:
        n = float(str(v).replace(',', '').strip())
        return n if n == n else None
    except (TypeError, ValueError):
        return None


def _limpiar(lista):
    """Normaliza la lista de parametros; ignora filas vacias y repite el error de duplicados."""
    out, vistos = [], set()
    for f in (lista if isinstance(lista, list) else []):
        f = f or {}
        prod = ' '.join(str(f.get('producto') or '').split()).upper()[:80]
        if not prod:
            continue
        if prod in vistos:
            raise ValueError('Producto duplicado: ' + prod)
        vistos.add(prod)
        kg = _num(f.get('kg_rollo'))
        pz = _num(f.get('piezas_rollo'))
        out.append({
            'producto': prod,
            'calibre': str(f.get('calibre') or '').strip()[:20],
            'kg_rollo': kg if kg and kg > 0 else None,
            'piezas_rollo': int(pz) if pz and pz > 0 and pz == int(pz) else None,
        })
    return out


def registrar_calculador(app, sb):

    def _leer():
        try:
            rows = sb.select('ajustes', select='valor', clave='eq.' + CLAVE)
            if rows and rows[0].get('valor'):
                return json.loads(rows[0]['valor'])
        except Exception:
            pass
        return [{'producto': p, 'calibre': c, 'kg_rollo': k, 'piezas_rollo': z} for p, c, k, z in PET_INICIAL]

    def _guardar(lista):
        sb.insert('ajustes', {'clave': CLAVE, 'valor': json.dumps(lista, ensure_ascii=False)},
                  upsert=True, on_conflict='clave', return_rows=False)

    def _puede_editar(correo):
        correo = (correo or '').strip().lower()
        if not correo:
            return False
        u = sb.select('users', select='rol,permisos', email='eq.' + correo)
        if not u:
            return False
        if (u[0].get('rol') or '') == 'admin' or (u[0].get('permisos') or '') == 'all':
            return True
        return 'calc_pet_param' in [p.strip() for p in (u[0].get('permisos') or '').split(',')]

    @app.route('/api/calc/pet/parametros', methods=['GET'])
    def calc_pet_param_get():
        return jsonify(_leer())

    @app.route('/api/calc/pet/parametros', methods=['POST'])
    def calc_pet_param_set():
        d = request.json or {}
        if not _puede_editar(d.get('usuario')):
            return jsonify({'ok': False, 'error': 'Sin permiso para editar parámetros de PET'}), 403
        try:
            lista = _limpiar(d.get('parametros'))
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        _guardar(lista)
        return jsonify({'ok': True, 'total': len(lista)})

    @app.route('/api/calc/pet/importar', methods=['POST'])
    def calc_pet_importar():
        """Lee la hoja 'Parametros' de Calculadora_PET.xlsx (Producto, Calibre, Kg rollo, Piezas por rollo)
        y reemplaza la lista. Con solo_vista=1 solo regresa lo que se importaria."""
        if not _puede_editar(request.form.get('usuario')):
            return jsonify({'ok': False, 'error': 'Sin permiso para editar parámetros de PET'}), 403
        f = request.files.get('archivo')
        if not f:
            return jsonify({'ok': False, 'error': 'Falta el archivo'}), 400
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(f.read()), read_only=True, data_only=True)
        except Exception:
            return jsonify({'ok': False, 'error': 'No se pudo leer el Excel (.xlsx)'}), 400
        ws = next((wb[n] for n in wb.sheetnames if n.strip().lower().startswith('parametro')), wb.active)
        filas, cols = [], None
        for row in ws.iter_rows(values_only=True):
            celdas = [str(c or '').strip().lower() for c in row]
            if cols is None:
                if 'producto' in celdas:
                    i = celdas.index('producto')
                    cols = (i, i + 1, i + 2, i + 3)
                continue
            vals = [row[c] if c < len(row) else None for c in cols]
            if vals[0] in (None, ''):
                continue
            filas.append({'producto': vals[0], 'calibre': vals[1], 'kg_rollo': vals[2], 'piezas_rollo': vals[3]})
        if cols is None:
            return jsonify({'ok': False, 'error': 'No encontré la columna "Producto"'}), 400
        try:
            lista = _limpiar(filas)
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        if not lista:
            return jsonify({'ok': False, 'error': 'El archivo no trae productos'}), 400
        if request.form.get('solo_vista') != '1':
            _guardar(lista)
        return jsonify({'ok': True, 'total': len(lista), 'parametros': lista})
