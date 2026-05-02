#!/usr/bin/env python3
"""
LibreDTE Enterprise — Exportador de XML de DTE emitidos y recibidos.
Copyright (C) 2026 LibreDTE <https://www.libredte.cl>

This program is free software: you can redistribute it and/or modify
it under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

This program is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU Affero General Public License for more details.

You should have received a copy of the GNU Affero General Public License
along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""

import argparse
import base64
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

import requests
import yaml
from dotenv import load_dotenv


DEFAULT_BASE_URL = 'https://libredte.cl'
DEFAULT_MESES_SIN_CACHE_LISTADO = 3

ENV_HASH = 'LIBREDTE_ENTERPRISE_HASH'
ENV_RUT = 'LIBREDTE_ENTERPRISE_RUT'
ENV_DESDE = 'LIBREDTE_ENTERPRISE_DESDE'
ENV_HASTA = 'LIBREDTE_ENTERPRISE_HASTA'
ENV_URL = 'LIBREDTE_ENTERPRISE_URL'
ENV_MESES_SIN_CACHE_LISTADO = 'LIBREDTE_ENTERPRISE_MESES_SIN_CACHE_LISTADO'


def cargar_dotenv() -> None:
    """Carga .env desde el directorio del script y, si aplica, desde el CWD."""
    raiz_script = Path(__file__).resolve().parent
    load_dotenv(raiz_script / '.env')
    load_dotenv()


# ---------------------------------------------------------------------------
# RUT helpers
# ---------------------------------------------------------------------------

def calcular_dv(rut: int) -> str:
    """Dígito verificador de un RUT chileno (sin puntos ni guión)."""
    suma = 0
    factor = 2
    for digito in reversed(str(rut)):
        suma += int(digito) * factor
        factor = (factor % 7) + 2
    resto = 11 - (suma % 11)
    if resto == 11:
        return '0'
    if resto == 10:
        return 'K'
    return str(resto)


def rut_con_dv(rut: int) -> str:
    return f'{rut}-{calcular_dv(rut)}'


def normalizar_rut_sin_dv(texto: str) -> int:
    """
    Obtiene el RUT numérico sin DV desde texto típico de .env o CLI.

    Acepta: 76192083, "76192083", 76.192.083, 76192083-4, espacios, BOM inicial.
    """
    s = texto.strip().strip('\ufeff').strip('"').strip("'")
    s = s.replace('.', '').replace(' ', '').replace('_', '')
    if not s:
        raise ValueError('valor vacío')
    if '-' in s:
        s = s.split('-', 1)[0]
    solo_digitos = ''.join(c for c in s if c.isdigit())
    if not solo_digitos:
        raise ValueError(f'no se encontraron dígitos en {texto!r}')
    return int(solo_digitos)


def argparse_rut_sin_dv(valor: str) -> int:
    try:
        return normalizar_rut_sin_dv(valor)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


# ---------------------------------------------------------------------------
# Períodos
# ---------------------------------------------------------------------------

def periodos_entre(desde: str, hasta: str) -> list[str]:
    """Lista de períodos YYYYMM entre desde y hasta, ambos inclusive."""
    periodos = []
    y, m = int(desde[:4]), int(desde[4:])
    y_h, m_h = int(hasta[:4]), int(hasta[4:])
    while (y, m) <= (y_h, m_h):
        periodos.append(f'{y}{m:02d}')
        m += 1
        if m > 12:
            m = 1
            y += 1
    return periodos


def ultimos_periodos_yyyymm(n_meses: int, ref: Optional[datetime] = None) -> frozenset:
    """
    Los ``n_meses`` períodos YYYYMM contando el mes de ``ref`` (inclusive),
    retrocediendo mes a mes. Si ``n_meses`` <= 0, conjunto vacío.
    """
    if n_meses <= 0:
        return frozenset()
    ref = ref or datetime.today()
    y, m = ref.year, ref.month
    out = []
    for _ in range(n_meses):
        out.append(f'{y}{m:02d}')
        m -= 1
        if m < 1:
            m = 12
            y -= 1
    return frozenset(out)


def listado_debe_consultar_api(periodo: str, meses_sin_cache: int, ref: Optional[datetime] = None) -> bool:
    """Si es True, no se usa listado.json en disco: siempre se consulta la API."""
    if meses_sin_cache <= 0:
        return False
    return periodo in ultimos_periodos_yyyymm(meses_sin_cache, ref)


# ---------------------------------------------------------------------------
# Rutas de archivos XML (porta la lógica PHP al script)
# ---------------------------------------------------------------------------

def fecha_a_periodo(fecha: str) -> str:
    """'2020-06-15' → '202006'"""
    return fecha.replace('-', '')[:6]


def document_id_emitido(rut: int, dte: int, folio: int) -> str:
    return f'LibreDTE_{rut_con_dv(rut)}_T{dte:03d}F{folio:012d}'


def document_id_recibido(emisor: int, dte: int, folio: int) -> str:
    return f'LibreDTE_{rut_con_dv(emisor)}_T{dte:03d}F{folio:012d}'


def xml_relpath_emitido(fecha: str, dte: int, folio: int, rut: int) -> Path:
    periodo = fecha_a_periodo(fecha)
    doc_id = document_id_emitido(rut, dte, folio)
    return Path('dte_emitidos') / periodo / f'{dte:03d}' / f'{doc_id}.xml'


def xml_relpath_recibido(fecha: str, dte: int, folio: int, emisor: int) -> Path:
    periodo = fecha_a_periodo(fecha)
    doc_id = document_id_recibido(emisor, dte, folio)
    return Path('dte_recibidos') / periodo / f'{dte:03d}' / f'{doc_id}.xml'


# ---------------------------------------------------------------------------
# API client
# ---------------------------------------------------------------------------

def get_session(hash_usuario: str) -> requests.Session:
    """Sesión HTTP con autenticación Basic Auth (usuario='X', pass=hash)."""
    session = requests.Session()
    session.auth = ('X', hash_usuario)
    session.headers.update({'Accept': 'application/json'})
    return session


def fetch_listado(session: requests.Session, base_url: str, tipo: str, rut: int, periodo: str) -> list:
    """Obtiene el listado de documentos de la API para un período."""
    if tipo == 'emitidos':
        url = f'{base_url}/api/dte/dte_emitidos/buscar/{rut}'
    else:
        url = f'{base_url}/api/dte/dte_recibidos/buscar/{rut}'
    resp = session.post(url, json={'periodo': int(periodo)})
    if resp.ok:
        return resp.json()

    # LibreDTE a veces responde 404 con cuerpo JSON `[]` cuando no hay documentos en el período.
    if resp.status_code == 404:
        try:
            body = resp.json()
        except ValueError:
            print(
                f'  [aviso] listado {tipo} {periodo}: HTTP 404 sin JSON válido; '
                f'se asume sin documentos.',
                file=sys.stderr,
            )
            return []
        if isinstance(body, list):
            return body
        print(
            f'  [aviso] listado {tipo} {periodo}: HTTP 404 con JSON que no es una lista; '
            f'se asume sin documentos.',
            file=sys.stderr,
        )
        return []

    resp.raise_for_status()


def decode_xml_response(resp: requests.Response) -> bytes:
    """
    La API devuelve el XML codificado en base64.
    Para recibidos viene como JSON string; para emitidos puede ser texto plano.
    """
    try:
        valor = json.loads(resp.text)
    except (json.JSONDecodeError, ValueError):
        valor = resp.text
    if isinstance(valor, str):
        valor = valor.strip().strip('"')
    return base64.b64decode(valor)


def fetch_xml_emitido(session: requests.Session, base_url: str, rut: int, dte: int, folio: int) -> bytes:
    url = f'{base_url}/api/dte/dte_emitidos/xml/{dte}/{folio}/{rut}'
    resp = session.get(url)
    resp.raise_for_status()
    return decode_xml_response(resp)


def fetch_xml_recibido(session: requests.Session, base_url: str, receptor: int, emisor: int, dte: int, folio: int) -> bytes:
    url = f'{base_url}/api/dte/dte_recibidos/xml/{emisor}/{dte}/{folio}/{receptor}'
    resp = session.get(url)
    resp.raise_for_status()
    return decode_xml_response(resp)


# ---------------------------------------------------------------------------
# Caché de listados JSON
# ---------------------------------------------------------------------------

def listado_cache_path(export_dir: Path, tipo: str, periodo: str) -> Path:
    return export_dir / f'dte_{tipo}' / periodo / 'listado.json'


def guardar_metadatos_dte_yaml(doc: object, path_yaml: Path, listado_fresco: bool) -> None:
    """
    Vuelca el objeto del listado en YAML junto al XML (misma ruta, .yaml).

    - Listado desde caché y el YAML ya existe: no escribe.
    - Listado desde caché y el YAML no existe: crea el YAML.
    - Listado recién obtenido de la API: siempre escribe (pisa el YAML si existía).
    """
    if not listado_fresco and path_yaml.exists():
        return
    path_yaml.parent.mkdir(parents=True, exist_ok=True)
    with path_yaml.open('w', encoding='utf-8') as f:
        yaml.safe_dump(
            doc,
            f,
            allow_unicode=True,
            default_flow_style=False,
            sort_keys=False,
        )


def cargar_o_descargar_listado(
    session: requests.Session,
    base_url: str,
    export_dir: Path,
    tipo: str,
    rut: int,
    periodo: str,
    meses_sin_cache: int,
) -> tuple[list, bool]:
    """
    Devuelve (documentos, listado_fresco).

    ``listado_fresco`` es True si el listado se obtuvo de la API en esta ejecución
    (y se reescribió listado.json); False si se cargó desde listado.json en caché.
    """
    cache = listado_cache_path(export_dir, tipo, periodo)
    forzar_api = listado_debe_consultar_api(periodo, meses_sin_cache)

    if cache.exists() and not forzar_api:
        print(f'  [caché] Listado {tipo} {periodo}')
        with cache.open(encoding='utf-8') as f:
            return json.load(f), False

    if forzar_api:
        motivo = f'últimos {meses_sin_cache} meses sin caché'
        print(f'  [API]   Listado {tipo} {periodo} ({motivo})...', end=' ', flush=True)
    else:
        print(f'  [API]   Listado {tipo} {periodo}...', end=' ', flush=True)
    docs = fetch_listado(session, base_url, tipo, rut, periodo)
    print(f'{len(docs)} documentos')

    cache.parent.mkdir(parents=True, exist_ok=True)
    with cache.open('w', encoding='utf-8') as f:
        json.dump(docs, f, ensure_ascii=False, indent=2)

    return docs, True


# ---------------------------------------------------------------------------
# Exportadores
# ---------------------------------------------------------------------------

# Ancho fijo de la columna «ruta relativa» o «mensaje de error» (tabla de progreso).
ANCHO_COL_RUTA_O_ERROR = 72


def _celda_ruta_o_error(texto: str) -> str:
    s = str(texto)
    if len(s) <= ANCHO_COL_RUTA_O_ERROR:
        return s.ljust(ANCHO_COL_RUTA_O_ERROR)
    return s[: ANCHO_COL_RUTA_O_ERROR - 1] + '\u2026'


def _celda_avance_docs(idx: int, total_docs: int) -> str:
    w = len(str(total_docs))
    ancho_col = 2 * w + 1
    celda = f'{idx:>{w}}/{total_docs}'
    return celda.ljust(ancho_col)


def _celda_porciento_entero(pct: float) -> str:
    """Parte entera del %, alineada en 4 caracteres + literal % (p. ej. '  42%')."""
    pct_i = min(100, max(0, int(round(pct))))
    return f'{pct_i:>4}%'


def linea_progreso_export(periodo: str, marca: str, mensaje: str, idx: int, total_docs: int, pct: float) -> str:
    return (
        f'  {periodo}  {marca:<2}  {_celda_ruta_o_error(mensaje)}  '
        f'{_celda_avance_docs(idx, total_docs)}  {_celda_porciento_entero(pct)}'
    )


def exportar_emitidos(
    session: requests.Session,
    base_url: str,
    rut: int,
    periodos: list[str],
    export_dir: Path,
    meses_sin_cache: int,
) -> None:
    print('\n=== DTE EMITIDOS ===')
    for periodo in periodos:
        print(f'\nPeríodo {periodo}')
        docs, listado_fresco = cargar_o_descargar_listado(
            session, base_url, export_dir, 'emitidos', rut, periodo, meses_sin_cache
        )
        if not docs:
            print('  Sin documentos.')
            continue

        nuevos = omitidos = errores = 0
        total_docs = len(docs)
        for idx, doc in enumerate(docs, start=1):
            fecha = doc.get('fecha', '')
            dte = int(doc.get('dte', 0))
            folio = int(doc.get('folio', 0))

            rel = xml_relpath_emitido(fecha, dte, folio, rut)
            dest = export_dir / rel
            path_yaml = dest.with_suffix('.yaml')
            guardar_metadatos_dte_yaml(doc, path_yaml, listado_fresco)
            pct = 100.0 * idx / total_docs

            if dest.exists():
                omitidos += 1
                continue

            try:
                xml_bytes = fetch_xml_emitido(session, base_url, rut, dte, folio)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(xml_bytes)
                nuevos += 1
                print(linea_progreso_export(periodo, '✓', rel, idx, total_docs, pct))
            except requests.HTTPError as e:
                errores += 1
                msg_err = f'T{dte:03d} F{folio} — HTTP {e.response.status_code}'
                print(linea_progreso_export(periodo, '✗', msg_err, idx, total_docs, pct), file=sys.stderr)
            except Exception as e:
                errores += 1
                msg_err = f'T{dte:03d} F{folio} — {e}'
                print(linea_progreso_export(periodo, '✗', msg_err, idx, total_docs, pct), file=sys.stderr)

        print(f'  Nuevos: {nuevos} | Ya descargados: {omitidos} | Errores: {errores}')


def exportar_recibidos(
    session: requests.Session,
    base_url: str,
    rut: int,
    periodos: list[str],
    export_dir: Path,
    meses_sin_cache: int,
) -> None:
    print('\n=== DTE RECIBIDOS ===')
    for periodo in periodos:
        print(f'\nPeríodo {periodo}')
        docs, listado_fresco = cargar_o_descargar_listado(
            session, base_url, export_dir, 'recibidos', rut, periodo, meses_sin_cache
        )
        if not docs:
            print('  Sin documentos.')
            continue

        nuevos = omitidos = sin_xml = errores = 0
        total_docs = len(docs)
        for idx, doc in enumerate(docs, start=1):
            fecha = doc.get('fecha', '')
            dte = int(doc.get('dte', 0))
            folio = int(doc.get('folio', 0))
            emisor = int(doc.get('emisor', 0))

            rel = xml_relpath_recibido(fecha, dte, folio, emisor)
            dest = export_dir / rel
            path_yaml = dest.with_suffix('.yaml')
            guardar_metadatos_dte_yaml(doc, path_yaml, listado_fresco)
            pct = 100.0 * idx / total_docs

            if doc.get('intercambio') is None:
                sin_xml += 1
                continue

            if dest.exists():
                omitidos += 1
                continue

            try:
                xml_bytes = fetch_xml_recibido(session, base_url, rut, emisor, dte, folio)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(xml_bytes)
                nuevos += 1
                print(linea_progreso_export(periodo, '✓', rel, idx, total_docs, pct))
            except requests.HTTPError as e:
                errores += 1
                msg_err = f'emisor {emisor} T{dte:03d} F{folio} — HTTP {e.response.status_code}'
                print(linea_progreso_export(periodo, '✗', msg_err, idx, total_docs, pct), file=sys.stderr)
            except Exception as e:
                errores += 1
                msg_err = f'emisor {emisor} T{dte:03d} F{folio} — {e}'
                print(linea_progreso_export(periodo, '✗', msg_err, idx, total_docs, pct), file=sys.stderr)

        print(f'  Nuevos: {nuevos} | Ya descargados: {omitidos} | Sin XML: {sin_xml} | Errores: {errores}')


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    cargar_dotenv()
    periodo_actual = datetime.today().strftime('%Y%m')

    parser = argparse.ArgumentParser(
        description='Exporta XML de DTE emitidos y recibidos desde LibreDTE Enterprise.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument('--hash', default=None, metavar='HASH',
                        help=f'Hash de autenticación (o {ENV_HASH} en .env)')
    parser.add_argument('--rut', default=None, type=argparse_rut_sin_dv, metavar='RUT',
                        help=f'RUT sin DV (o {ENV_RUT}; acepta puntos/guión/DV en .env)')
    parser.add_argument('--desde', default=None, metavar='YYYYMM',
                        help=f'Período de inicio (o {ENV_DESDE}; por defecto: mes en curso)')
    parser.add_argument('--hasta', default=None, metavar='YYYYMM',
                        help=f'Período de fin (o {ENV_HASTA}; por defecto: mes en curso)')
    parser.add_argument('--url', default=None, metavar='URL',
                        help=f'URL base de la API (o {ENV_URL}; por defecto: {DEFAULT_BASE_URL})')
    parser.add_argument(
        '--meses-sin-cache-listado',
        default=None,
        type=int,
        metavar='N',
        dest='meses_sin_cache_listado',
        help=(
            f'Meses calendario (desde hoy) sin caché de listado.json; 0 = siempre caché si existe '
            f'(o {ENV_MESES_SIN_CACHE_LISTADO}; por defecto: {DEFAULT_MESES_SIN_CACHE_LISTADO})'
        ),
    )
    args = parser.parse_args()

    hash_usuario = args.hash or os.environ.get(ENV_HASH, '').strip() or None
    rut = args.rut
    if rut is None:
        env_rut = os.environ.get(ENV_RUT, '')
        if env_rut.strip():
            try:
                rut = normalizar_rut_sin_dv(env_rut)
            except ValueError as e:
                parser.error(
                    f'{ENV_RUT} inválido ({e}). Valor recibido: {env_rut!r}. '
                    f'Si exportaste {ENV_RUT} en el shell, tiene prioridad sobre .env '
                    f'(python-dotenv no sobrescribe variables ya definidas).'
                )

    desde = (args.desde or os.environ.get(ENV_DESDE, '').strip() or periodo_actual)
    hasta = (args.hasta or os.environ.get(ENV_HASTA, '').strip() or periodo_actual)
    base_url = (args.url or os.environ.get(ENV_URL, '').strip() or DEFAULT_BASE_URL)
    base_url = base_url.rstrip('/')

    if args.meses_sin_cache_listado is not None:
        meses_sin_cache = args.meses_sin_cache_listado
    else:
        env_meses = os.environ.get(ENV_MESES_SIN_CACHE_LISTADO, '').strip()
        if env_meses:
            try:
                meses_sin_cache = int(env_meses)
            except ValueError:
                parser.error(
                    f'{ENV_MESES_SIN_CACHE_LISTADO} debe ser un entero (ej. 3 o 0). Valor: {env_meses!r}'
                )
        else:
            meses_sin_cache = DEFAULT_MESES_SIN_CACHE_LISTADO

    if meses_sin_cache < 0:
        parser.error('--meses-sin-cache-listado no puede ser negativo.')

    if not hash_usuario:
        parser.error(
            f'Falta el hash de autenticación: use --hash o defina {ENV_HASH} en .env / entorno.'
        )
    if rut is None:
        parser.error(
            f'Falta el RUT del contribuyente: use --rut o defina {ENV_RUT} en .env / entorno.'
        )

    if desde > hasta:
        parser.error('--desde no puede ser posterior a --hasta')

    periodos = periodos_entre(desde, hasta)
    export_dir = Path('var') / 'export' / str(rut)

    print(f'Contribuyente : {rut_con_dv(rut)}')
    print(f'Períodos      : {desde} → {hasta} ({len(periodos)} período(s))')
    print(f'Directorio    : {export_dir}')
    print(f'API           : {base_url}')
    if meses_sin_cache <= 0:
        print('Listado JSON  : caché habilitado para todos los períodos (N=0)')
    else:
        recientes = sorted(ultimos_periodos_yyyymm(meses_sin_cache), reverse=True)
        print(
            f'Listado JSON  : sin caché en últimos {meses_sin_cache} mes(es) calendario '
            f'({", ".join(recientes)})'
        )

    session = get_session(hash_usuario)

    exportar_emitidos(session, base_url, rut, periodos, export_dir, meses_sin_cache)
    exportar_recibidos(session, base_url, rut, periodos, export_dir, meses_sin_cache)

    print('\n¡Exportación completada!')


if __name__ == '__main__':
    main()
