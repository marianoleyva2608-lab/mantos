"""Catalogo de Productos (producto terminado). Se registra desde app.py."""
import io, base64, datetime
import unicodedata as _ud
import openpyxl
from flask import request, jsonify, send_file


def _error_supabase(e):
    """Convierte un error de Supabase en un mensaje entendible."""
    txt = ''
    try:
        txt = e.response.text or ''
    except Exception:
        txt = str(e)
    if 'productos' in txt and ('does not exist' in txt or 'PGRST205' in txt or 'schema cache' in txt):
        return ('Falta la tabla "productos" en Supabase: ejecuta schema_productos.sql en el SQL Editor '
                "(si ya lo ejecutaste, corre también: NOTIFY pgrst, 'reload schema';)")
    return 'Error de base de datos: ' + txt[:300]


def registrar_productos(app, sb):
    import requests as _rq

    @app.errorhandler(_rq.HTTPError)
    def _prod_http_error(e):
        # Solo da formato JSON a los errores del módulo; el resto sigue igual que antes
        if request.path.startswith('/api/productos'):
            return jsonify({'ok': False, 'error': _error_supabase(e)}), 500
        raise e

    # Tabla productos (schema_productos.sql). Editar: permiso "productos" o admin.
    # Las fotos se sirven aparte para que la lista cargue rapido.
    PROD_COLS_LISTA = 'id,numero_parte,descripcion,cantidad,costo,referencia,extras,notas,tiene_foto,creado_por,creado,actualizado'


    def _prod_puede_editar(correo):
        correo = (correo or '').strip().lower()
        if not correo:
            return False
        u = sb.select('users', select='rol,permisos', email='eq.' + correo)
        if not u:
            return False
        if (u[0].get('rol') or '') == 'admin' or (u[0].get('permisos') or '') == 'all':
            return True
        return 'productos' in [p.strip() for p in (u[0].get('permisos') or '').split(',')]


    def _prod_num(v):
        try:
            return float(str(v).replace(',', '').replace('$', '').strip() or 0)
        except (TypeError, ValueError):
            return 0.0


    def _prod_extras(v):
        out = []
        for e in (v if isinstance(v, list) else []):
            campo = ' '.join(str((e or {}).get('campo') or '').split())[:60]
            valor = str((e or {}).get('valor') or '').strip()[:300]
            if campo:
                out.append({'campo': campo, 'valor': valor})
        return out[:30]


    def _prod_limpiar(d):
        return {
            'numero_parte': ' '.join(str(d.get('numero_parte') or '').split()).upper()[:60],
            'descripcion': str(d.get('descripcion') or '').strip()[:300],
            'cantidad': _prod_num(d.get('cantidad')),
            'costo': _prod_num(d.get('costo')),
            'referencia': str(d.get('referencia') or '').strip()[:200],
            'extras': _prod_extras(d.get('extras')),
            'notas': str(d.get('notas') or '').strip()[:1000],
        }


    def _prod_np_duplicado(np_, excluir_id=None):
        if not np_:
            return False
        rows = sb.select('productos', select='id,numero_parte')
        return any(str(r['id']) != str(excluir_id) and (r.get('numero_parte') or '').upper() == np_ for r in rows)


    @app.route('/api/productos', methods=['GET'])
    def prod_lista():
        return jsonify(sb.select('productos', select=PROD_COLS_LISTA, order='descripcion.asc'))


    @app.route('/api/productos/<int:pid>/foto', methods=['GET'])
    def prod_foto(pid):
        rows = sb.select('productos', select='foto_b64', id='eq.' + str(pid))
        b64 = rows[0].get('foto_b64') if rows else ''
        if not b64:
            return ('', 404)
        resp = send_file(io.BytesIO(base64.b64decode(b64)), mimetype='image/jpeg')
        resp.headers['Cache-Control'] = 'no-cache'
        return resp


    @app.route('/api/productos', methods=['POST'])
    @app.route('/api/productos/<int:pid>', methods=['PUT'])
    def prod_guardar(pid=None):
        d = request.json or {}
        usuario = d.get('usuario')
        if not _prod_puede_editar(usuario):
            return jsonify({'ok': False, 'error': 'No tienes permiso para editar el catálogo de productos'}), 403
        data = _prod_limpiar(d)
        if not data['descripcion']:
            return jsonify({'ok': False, 'error': 'La descripción es obligatoria'}), 400
        if _prod_np_duplicado(data['numero_parte'], pid):
            return jsonify({'ok': False, 'error': 'Ya existe un producto con el número de parte ' + data['numero_parte']}), 400
        if 'foto_b64' in d:  # '' = quitar foto; ausente = no tocarla
            foto = (d.get('foto_b64') or '').split(',')[-1].strip()
            data['foto_b64'] = foto
            data['tiene_foto'] = bool(foto)
        data['actualizado'] = datetime.datetime.utcnow().isoformat() + 'Z'
        if pid:
            sb.update('productos', data, return_rows=False, id='eq.' + str(pid))
        else:
            data['creado_por'] = (usuario or '').strip().lower()
            pid = sb.insert('productos', data)[0]['id']
        fila = sb.select('productos', select=PROD_COLS_LISTA, id='eq.' + str(pid))
        return jsonify({'ok': True, 'producto': fila[0] if fila else None})


    @app.route('/api/productos/<int:pid>', methods=['DELETE'])
    def prod_borrar(pid):
        if not _prod_puede_editar(request.args.get('usuario')):
            return jsonify({'ok': False, 'error': 'No tienes permiso'}), 403
        sb.delete('productos', return_rows=False, id='eq.' + str(pid))
        return jsonify({'ok': True})


    @app.route('/api/productos/bulk-delete', methods=['POST'])
    def prod_borrar_varios():
        """Borra varios productos a la vez (p. ej. los que ya se vendieron)."""
        d = request.json or {}
        if not _prod_puede_editar(d.get('usuario')):
            return jsonify({'ok': False, 'error': 'No tienes permiso'}), 403
        ids = sorted({int(i) for i in (d.get('ids') or []) if str(i).isdigit()})
        if not ids:
            return jsonify({'ok': False, 'error': 'No seleccionaste productos'}), 400
        borrados = 0
        for i in range(0, len(ids), 200):
            parte = ids[i:i + 200]
            sb.delete('productos', return_rows=False, id='in.(' + ','.join(map(str, parte)) + ')')
            borrados += len(parte)
        return jsonify({'ok': True, 'borrados': borrados})


    # Encabezados reconocidos al importar; cualquier otra columna con datos
    # se guarda como campo extra con el nombre de su encabezado.
    _PROD_ENCABEZADOS = {
        'numero_parte': ('NUMERO DE PARTE', 'NO. DE PARTE', 'NO DE PARTE', 'NUM. DE PARTE', 'N° DE PARTE',
                         'NUMERO PARTE', 'NP', 'CODIGO', 'CODIGO PRODUCTO', 'PART NUMBER'),
        'descripcion': ('DESCRIPCION', 'PRODUCTO', 'NOMBRE'),
        'cantidad': ('CANTIDAD', 'CANT', 'CANT.', 'EXISTENCIA', 'STOCK'),
        'costo': ('COSTO', 'COSTO UNITARIO', 'PRECIO', 'COSTO UNIT.'),
        'referencia': ('REFERENCIA', 'REF', 'REF.'),
        'notas': ('NOTAS', 'OBSERVACIONES', 'COMENTARIOS'),
    }


    def _prod_norm(s):
        s = ' '.join(str(s or '').split()).upper()
        return ''.join(c for c in _ud.normalize('NFD', s) if _ud.category(c) != 'Mn')


    @app.route('/api/productos/import', methods=['POST'])
    def prod_importar():
        """Importa/actualiza desde Excel. Empata por número de parte (si no hay,
        por descripción); NO borra los productos que no vengan en el archivo.
        Con solo_vista=1 devuelve el resumen sin guardar."""
        if not _prod_puede_editar(request.form.get('usuario')):
            return jsonify({'ok': False, 'error': 'No tienes permiso'}), 403
        f = request.files.get('archivo')
        if not f:
            return jsonify({'ok': False, 'error': 'Falta el archivo'}), 400
        try:
            ws = openpyxl.load_workbook(io.BytesIO(f.read()), read_only=True, data_only=True).active
        except Exception:
            return jsonify({'ok': False, 'error': 'No se pudo leer el Excel (.xlsx)'}), 400
        cols, encabezados, filas = None, [], []
        for fila in ws.iter_rows(values_only=True):
            if cols is None:
                mapa = {}
                for i, v in enumerate(_prod_norm(x) for x in fila):
                    for campo, nombres in _PROD_ENCABEZADOS.items():
                        if v in nombres and campo not in mapa:
                            mapa[campo] = i
                if 'descripcion' in mapa:
                    cols = mapa
                    encabezados = [' '.join(str(v or '').split()) for v in fila]
                continue
            if not any(v not in (None, '') for v in fila):
                continue
            d = {campo: (fila[i] if i < len(fila) and fila[i] is not None else '') for campo, i in cols.items()}
            usados = set(cols.values())
            d['extras'] = [{'campo': encabezados[i], 'valor': str(v).strip()}
                           for i, v in enumerate(fila)
                           if i not in usados and i < len(encabezados) and encabezados[i] and v not in (None, '')]
            p = _prod_limpiar(d)
            if p['descripcion']:
                filas.append(p)
        if cols is None:
            return jsonify({'ok': False, 'error': 'No encontré la columna "DESCRIPCIÓN" en el Excel'}), 400
        if not filas:
            return jsonify({'ok': False, 'error': 'El archivo no trae productos'}), 400
        existentes = sb.select('productos', select='id,numero_parte,descripcion')
        por_np = {e['numero_parte'].upper(): e['id'] for e in existentes if e.get('numero_parte')}
        por_desc = {e['descripcion'].upper(): e['id'] for e in existentes if not e.get('numero_parte')}
        nuevos, actualizar, vistos = [], [], set()
        for p in filas:
            clave = p['numero_parte'] or ('D:' + p['descripcion'].upper())
            if clave in vistos:  # repetido dentro del mismo archivo: gana el primero
                continue
            vistos.add(clave)
            pid = por_np.get(p['numero_parte']) if p['numero_parte'] else por_desc.get(p['descripcion'].upper())
            (actualizar if pid else nuevos).append((pid, p))
        if request.form.get('solo_vista') == '1':
            return jsonify({'ok': True, 'nuevos': len(nuevos), 'actualizados': len(actualizar),
                            'total_actual': len(existentes),
                            'extras': sorted({e['campo'] for _, p in nuevos + actualizar for e in p['extras']})})
        ahora = datetime.datetime.utcnow().isoformat() + 'Z'
        usuario = (request.form.get('usuario') or '').strip().lower()
        # Al actualizar solo se tocan las columnas que trae el archivo
        trae = set(cols) | ({'extras'} if any(h for i, h in enumerate(encabezados) if i not in cols.values()) else set())
        for pid, p in actualizar:
            p = {k: v for k, v in p.items() if k in trae}
            p['actualizado'] = ahora
            sb.update('productos', p, return_rows=False, id='eq.' + str(pid))
        lote = []
        for _, p in nuevos:
            p.update({'actualizado': ahora, 'creado_por': usuario})
            lote.append(p)
        for i in range(0, len(lote), 200):
            sb.insert('productos', lote[i:i + 200], return_rows=False)
        return jsonify({'ok': True, 'nuevos': len(nuevos), 'actualizados': len(actualizar)})


    @app.route('/api/productos/export/pdf', methods=['GET'])
    def prod_exportar_pdf():
        """Todos los productos en PDF horizontal, con foto miniatura y total."""
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib import colors
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
        from reportlab.lib.styles import ParagraphStyle
        from reportlab.lib.enums import TA_CENTER, TA_RIGHT
        from html import escape as esc

        con_fotos = request.args.get('fotos', '1') != '0'
        rows = sb.select('productos', select=PROD_COLS_LISTA + (',foto_b64' if con_fotos else ''),
                         order='descripcion.asc')

        VERDE_OSC, VERDE, GRIS = colors.HexColor('#1F5C2E'), colors.HexColor('#2E7D32'), colors.HexColor('#F5F5F5')

        def ps(size=7.5, bold=False, color=colors.black, align=0):
            return ParagraphStyle('p', fontSize=size, leading=size + 2, textColor=color, alignment=align,
                                  fontName='Helvetica-Bold' if bold else 'Helvetica')

        def money(n):
            return '${:,.2f}'.format(float(n or 0))

        def num(n):
            n = float(n or 0)
            return '{:,.0f}'.format(n) if n == int(n) else '{:,.3f}'.format(n).rstrip('0')

        # Sin costos en el PDF (se reparte en mostrar el producto)
        CW = [18*mm, 30*mm, 85*mm, 20*mm, 40*mm, 63*mm, 25*mm]
        if not con_fotos:
            CW[2] += CW[0]
            CW = CW[1:]
        ancho = sum(CW)

        buf = io.BytesIO()
        doc = SimpleDocTemplate(buf, pagesize=landscape(A4), leftMargin=8*mm, rightMargin=8*mm,
                                topMargin=8*mm, bottomMargin=10*mm, title='Catálogo de Productos')
        story = []
        t = Table([[Paragraph('CATÁLOGO DE PRODUCTOS — PRODUCTO TERMINADO | AD-PACK', ps(12, True, colors.white, TA_CENTER))]],
                  colWidths=[ancho])
        t.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), VERDE_OSC),
                               ('TOPPADDING', (0, 0), (-1, -1), 5), ('BOTTOMPADDING', (0, 0), (-1, -1), 5)]))
        story.append(t)
        total_piezas = sum(float(r.get('cantidad') or 0) for r in rows)
        s = Table([['Productos: %d' % len(rows), 'Piezas: ' + num(total_piezas),
                    'Fecha: ' + datetime.date.today().strftime('%d/%m/%Y')]], colWidths=[ancho / 3] * 3)
        s.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, -1), VERDE), ('TEXTCOLOR', (0, 0), (-1, -1), colors.white),
                               ('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold'), ('FONTSIZE', (0, 0), (-1, -1), 8),
                               ('TOPPADDING', (0, 0), (-1, -1), 3), ('BOTTOMPADDING', (0, 0), (-1, -1), 3)]))
        story += [s, Spacer(1, 2*mm)]

        enc = ['No. de parte', 'Descripción', 'Cantidad', 'Referencia', 'Campos adicionales', 'Notas']
        if con_fotos:
            enc = ['Foto'] + enc
        data = [[Paragraph(h, ps(7.5, True, colors.white, TA_CENTER)) for h in enc]]
        for r in rows:
            extras = '<br/>'.join('<b>%s:</b> %s' % (esc(e.get('campo') or ''), esc(e.get('valor') or ''))
                                  for e in (r.get('extras') or []))
            fila = [Paragraph(esc(r.get('numero_parte') or ''), ps(7.5, True)),
                    Paragraph(esc(r.get('descripcion') or ''), ps()),
                    Paragraph(num(r.get('cantidad')), ps(align=TA_RIGHT)),
                    Paragraph(esc(r.get('referencia') or ''), ps()),
                    Paragraph(extras, ps(6.5)),
                    Paragraph(esc(r.get('notas') or ''), ps(6.5))]
            if con_fotos:
                img = ''
                if r.get('foto_b64'):
                    try:
                        img = Image(io.BytesIO(base64.b64decode(r['foto_b64'])), width=15*mm, height=15*mm,
                                    kind='proportional')
                    except Exception:
                        img = ''
                fila = [img] + fila
            data.append(fila)
        if not rows:
            data.append([''] * (len(enc) - 1) + [''])
            data[1][1 if con_fotos else 0] = Paragraph('Sin productos', ps())

        tb = Table(data, colWidths=CW, repeatRows=1)
        estilo = [('BACKGROUND', (0, 0), (-1, 0), VERDE),
                  ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#BDBDBD')),
                  ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
                  ('TOPPADDING', (0, 0), (-1, -1), 2), ('BOTTOMPADDING', (0, 0), (-1, -1), 2)]
        for k in range(2, len(data), 2):
            estilo.append(('BACKGROUND', (0, k), (-1, k), GRIS))
        tb.setStyle(TableStyle(estilo))
        story.append(tb)

        def pie(canvas, d):
            canvas.saveState()
            canvas.setFont('Helvetica', 7)
            canvas.drawRightString(landscape(A4)[0] - 8*mm, 5*mm, 'Página %d' % d.page)
            canvas.restoreState()

        doc.build(story, onFirstPage=pie, onLaterPages=pie)
        buf.seek(0)
        return send_file(buf, as_attachment=True,
                         download_name='Catalogo_Productos_' + datetime.date.today().isoformat() + '.pdf',
                         mimetype='application/pdf')


    @app.route('/api/productos/export/excel', methods=['GET'])
    def prod_exportar_excel():
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter
        rows = sb.select('productos', select=PROD_COLS_LISTA, order='descripcion.asc')
        extras = []
        for r in rows:
            for e in (r.get('extras') or []):
                if e.get('campo') and e['campo'] not in extras:
                    extras.append(e['campo'])
        enc = ['No. de parte', 'Descripción', 'Cantidad', 'Costo', 'Importe', 'Referencia'] + extras + ['Notas']
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Productos'
        ws.merge_cells('A1:' + get_column_letter(len(enc)) + '1')
        ws['A1'] = 'CATÁLOGO DE PRODUCTOS  |  AD-PACK  —  ' + datetime.date.today().strftime('%d/%m/%Y')
        ws['A1'].font = Font(bold=True, color='FFFFFF', size=13)
        ws['A1'].fill = PatternFill('solid', fgColor='1F5C2E')
        ws['A1'].alignment = Alignment(horizontal='center')
        thin = Side(style='thin', color='BDBDBD')
        borde = Border(left=thin, right=thin, top=thin, bottom=thin)
        for c, t in enumerate(enc, 1):
            cel = ws.cell(row=3, column=c, value=t)
            cel.font = Font(bold=True, color='FFFFFF')
            cel.fill = PatternFill('solid', fgColor='2E7D32')
            cel.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cel.border = borde
        fila = 4
        for r in rows:
            ex = {e.get('campo'): e.get('valor') for e in (r.get('extras') or [])}
            vals = ([r.get('numero_parte') or '', r.get('descripcion') or '', r.get('cantidad') or 0,
                     r.get('costo') or 0, '=C%d*D%d' % (fila, fila), r.get('referencia') or '']
                    + [ex.get(x, '') for x in extras] + [r.get('notas') or ''])
            for c, v in enumerate(vals, 1):
                ws.cell(row=fila, column=c, value=v).border = borde
            ws.cell(row=fila, column=4).number_format = '"$"#,##0.00'
            ws.cell(row=fila, column=5).number_format = '"$"#,##0.00'
            fila += 1
        if rows:
            ws.cell(row=fila, column=4, value='TOTAL').font = Font(bold=True)
            t = ws.cell(row=fila, column=5, value='=SUM(E4:E%d)' % (fila - 1))
            t.font = Font(bold=True)
            t.number_format = '"$"#,##0.00'
        for i, w in enumerate([16, 45, 11, 13, 14, 22] + [16] * len(extras) + [30], 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        ws.freeze_panes = 'A4'
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return send_file(buf, as_attachment=True,
                         download_name='Catalogo_Productos_' + datetime.date.today().isoformat() + '.xlsx',
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    # Cualquier falla del modulo regresa JSON con la causa (no la pagina 500 generica)
    import functools, traceback

    def _seguro(fn):
        @functools.wraps(fn)
        def envuelta(*a, **k):
            try:
                return fn(*a, **k)
            except _rq.HTTPError as e:
                return jsonify({'ok': False, 'error': _error_supabase(e)}), 500
            except Exception as e:
                traceback.print_exc()
                return jsonify({'ok': False, 'error': '%s: %s' % (type(e).__name__, str(e)[:300])}), 500
        return envuelta

    for nombre in list(app.view_functions):
        if nombre.startswith('prod_'):
            app.view_functions[nombre] = _seguro(app.view_functions[nombre])
