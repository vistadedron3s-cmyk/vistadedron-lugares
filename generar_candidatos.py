"""Genera los candidatos de "Descubrir lugares" a partir de extractos OSM (Geofabrik) y teselas de elevación Terrarium (AWS Open Data).

  python generar_candidatos.py [--cache=DIR] [--salida=DIR] [--umbral=40] ES CH ...
  python generar_candidatos.py --ensamblar --salida=DIR [--previo=DIR] [--version=TAG]
"""
import html
import json
import math
import os
import shutil
import sys
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone

import numpy as np
import osmium
from PIL import Image
from shapely.geometry import Point, shape
from shapely.ops import unary_union
from shapely.prepared import prep

UA = 'DroneApp-pipeline/1.0'
UA_WIKI = 'DroneApp-lugares/1.0 (https://github.com/vistadedron3s-cmyk/vistadedron-lugares)'
ESPEJO = 'https://download.openstreetmap.fr/extracts/'
TROCEAR = {'france', 'germany'}
GEOFABRIK = 'https://download.geofabrik.de'
NE_URL = 'https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_admin_0_countries.geojson'
GEOFABRIK_IDS = {
    'ES': ['spain', 'canary-islands'], 'PT': ['portugal', 'azores'], 'FR': ['france'],
    'DE': ['germany'], 'CH': ['switzerland'], 'LU': ['luxembourg'], 'FI': ['finland'],
    'IE': ['ireland-and-northern-ireland'], 'CY': ['cyprus'], 'IT': ['italy'],
    'AT': ['austria'], 'BE': ['belgium'], 'NL': ['netherlands'], 'GB': ['great-britain', 'ireland-and-northern-ireland'],
    'DK': ['denmark'], 'SE': ['sweden'], 'NO': ['norway'], 'IS': ['iceland'], 'PL': ['poland'],
    'CZ': ['czech-republic'], 'SK': ['slovakia'], 'HU': ['hungary'], 'SI': ['slovenia'],
    'HR': ['croatia'], 'GR': ['greece'], 'RO': ['romania'], 'BG': ['bulgaria'], 'EE': ['estonia'],
    'LV': ['latvia'], 'LT': ['lithuania'], 'MT': ['malta'], 'LI': ['liechtenstein'],
    'AD': ['andorra'], 'MC': ['monaco'], 'AL': ['albania'], 'BA': ['bosnia-herzegovina'],
    'ME': ['montenegro'], 'MK': ['macedonia'], 'RS': ['serbia'], 'XK': ['kosovo'],
}
PAISES = list(GEOFABRIK_IDS)
EXCLUIR = {'guadeloupe', 'guyane', 'martinique', 'mayotte', 'reunion', 'svalbard-janmayen'}
TESELA = 0.5

TIPOS = ['mirador', 'cumbre', 'playa', 'cascada', 'lago', 'embalse', 'cabo',
         'faro', 'castillo', 'duna', 'arco', 'glaciar', 'volcan',
         'acantilado', 'garganta', 'puerto', 'ruinas']
BASE = {'mirador': 30, 'cumbre': 28, 'playa': 22, 'cascada': 26, 'lago': 22,
        'embalse': 20, 'cabo': 28, 'faro': 22, 'castillo': 20, 'duna': 22,
        'arco': 26, 'glaciar': 24, 'volcan': 28, 'acantilado': 26, 'garganta': 24,
        'puerto': 22, 'ruinas': 18}
CON_AGUA = {'playa', 'cascada', 'lago', 'embalse', 'cabo', 'faro'}
CON_GENTE = {'playa', 'castillo', 'cascada', 'ruinas'}
MONTANA = {'cumbre', 'glaciar', 'volcan', 'puerto', 'garganta'}
CAMPOS = ['lat', 'lon', 'tipos', 'idoneidad', 'nombre', 'ele', 'relieve', 'flags',
          'confianza', 'componentes', 'edificios300m', 'aeroKm', 'foto']
COMPONENTES = ['base', 'relieve', 'dominancia', 'espacio', 'obstaculos', 'acceso', 'nombre', 'notable']

F_TENDIDO, F_CARRETERA, F_TREN, F_AERO, F_SENSIBLE, F_URBANO, F_AGUA, \
    F_GENTE, F_MONTANA, F_FRONTERA, F_SIN_ACCESO, F_POCO_MAPEADO = \
    [1 << i for i in range(12)]

D = 0.0025
B_TENDIDO, B_CARRETERA, B_TREN, B_ACCESO, B_SENSIBLE, B_AERO = [1 << i for i in range(6)]

CARRETERAS = {'motorway', 'trunk', 'primary', 'secondary', 'motorway_link',
              'trunk_link', 'primary_link'}
ACCESOS = {'track', 'path', 'footway', 'bridleway', 'unclassified', 'tertiary',
           'residential', 'service', 'living_street', 'steps'}
TRENES = {'rail', 'light_rail', 'narrow_gauge', 'subway', 'tram'}
AEROS = ('aerodrome', 'airstrip', 'heliport', 'helipad')
MILITAR = ('base', 'airfield', 'range', 'danger_area', 'barracks', 'naval_base')


def bajar(url, ruta, intentos=6):
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    candidatas = [url]
    if url.startswith(GEOFABRIK + '/') and url.endswith('.osm.pbf'):
        resto = url[len(GEOFABRIK) + 1:]
        candidatas += [ESPEJO + resto, ESPEJO + resto.replace('-', '_').replace('_latest.osm.pbf', '-latest.osm.pbf')]
    ultimo = None
    for u in candidatas:
        for i in range(intentos if u == url else 2):
            try:
                req = urllib.request.Request(u, headers={'User-Agent': UA})
                with urllib.request.urlopen(req, timeout=120) as r, open(ruta + '.tmp', 'wb') as f:
                    while True:
                        trozo = r.read(1 << 20)
                        if not trozo:
                            break
                        f.write(trozo)
                os.replace(ruta + '.tmp', ruta)
                if u != url:
                    print(f'::warning::descargado desde el espejo: {u}', flush=True)
                return True
            except Exception as e:
                ultimo = f'{u}: {e}'
                print(f'    reintento {i + 1} {ultimo}', flush=True)
                if isinstance(e, urllib.error.HTTPError) and e.code == 404:
                    break
                time.sleep(min(120, 10 * 2 ** i))
    print(f'::error::descarga fallida {ultimo}', flush=True)
    return False


def extractos(pais, cache):
    ruta = os.path.join(cache, 'geofabrik_index.json')
    if not os.path.exists(ruta):
        bajar(f'{GEOFABRIK}/index-v1-nogeom.json', ruta)
    with open(ruta, encoding='utf-8') as f:
        idx = json.load(f)['features']
    por_id = {x['properties']['id']: x['properties'] for x in idx}

    def expandir(i):
        hijos = [k for k, v in por_id.items()
                 if i in TROCEAR and v.get('parent') == i and k not in EXCLUIR]
        if not hijos:
            return [por_id[i]['urls']['pbf']]
        return [u for h in sorted(hijos) for u in expandir(h)]

    lista = [u for i in GEOFABRIK_IDS[pais] for u in expandir(i)]
    if not lista:
        raise SystemExit(f'Sin extractos para {pais}')
    return lista


def tipo_de(tags):
    t = tags.get
    if t('tourism') == 'viewpoint':
        return 'mirador'
    if t('natural') == 'peak' and t('name'):
        return 'cumbre'
    if t('natural') == 'volcano':
        return 'volcan'
    if t('natural') == 'beach':
        return 'playa'
    if t('waterway') == 'waterfall' or t('natural') == 'waterfall':
        return 'cascada'
    if t('natural') == 'cape':
        return 'cabo'
    if t('man_made') == 'lighthouse':
        return 'faro'
    if t('historic') == 'castle' and t('name'):
        return 'castillo'
    if t('natural') == 'dune':
        return 'duna'
    if t('natural') == 'arch':
        return 'arco'
    if t('natural') == 'glacier' and t('name'):
        return 'glaciar'
    if t('natural') == 'cliff':
        return 'acantilado'
    if t('natural') == 'gorge' or t('natural') == 'canyon':
        return 'garganta'
    if t('name') and (t('mountain_pass') == 'yes' or t('natural') == 'saddle'):
        return 'puerto'
    if t('historic') == 'ruins' and t('name') and (t('wikidata') or t('wikipedia')):
        return 'ruinas'
    agua = t('water')
    if t('name') and (agua in ('lake', 'reservoir') or
                      (t('natural') == 'water' and t('landuse') == 'reservoir')):
        return 'embalse' if agua == 'reservoir' or t('landuse') == 'reservoir' else 'lago'
    return None


class Rejilla:
    def __init__(self, s, w, n, e):
        self.lat0, self.lon0 = s, w
        self.h = int((n - s) / D) + 2
        self.w = int((e - w) / D) + 2
        self.edif = np.zeros((self.h, self.w), dtype=np.uint16)
        self.bits = np.zeros((self.h, self.w), dtype=np.uint8)

    def celda(self, lat, lon):
        i = int((lat - self.lat0) / D)
        j = int((lon - self.lon0) / D)
        if 0 <= i < self.h and 0 <= j < self.w:
            return i, j
        return None

    def marcar(self, lat, lon, bit):
        c = self.celda(lat, lon)
        if c:
            self.bits[c] |= bit

    def linea(self, coords, bit):
        for (la1, lo1), (la2, lo2) in zip(coords, coords[1:]):
            pasos = max(1, int(max(abs(la2 - la1), abs(lo2 - lo1)) / (D / 2)))
            if pasos > 4000:
                continue
            for k in range(pasos + 1):
                f = k / pasos
                self.marcar(la1 + (la2 - la1) * f, lo1 + (lo2 - lo1) * f, bit)

    def caja(self, s, w, n, e, bit):
        if (n - s) > 0.05 or (e - w) > 0.07:
            return
        a, b = self.celda(s, w), self.celda(n, e)
        if a is None or b is None:
            return
        self.bits[a[0]:b[0] + 1, a[1]:b[1] + 1] |= bit

    def ventana(self, lat, lon, radio_m):
        c = self.celda(lat, lon)
        if not c:
            return None
        ri = max(1, int(round(radio_m / (111320 * D))))
        rj = max(1, int(round(radio_m / (111320 * max(0.2, math.cos(math.radians(lat))) * D))))
        i, j = c
        return (slice(max(0, i - ri), i + ri + 1), slice(max(0, j - rj), j + rj + 1))


def _cand(tipo, tags, lat, lon):
    nombre = tags.get('name') or ''
    ele = tags.get('ele')
    try:
        ele = float(ele.replace(',', '.').split()[0]) if ele else None
    except ValueError:
        ele = None
    wikidata = (tags.get('wikidata') or '').split(';')[0].strip()
    commons = (tags.get('wikimedia_commons') or '').split(';')[0].strip()
    if not commons.startswith('File:'):
        m = re.search(r'commons\.wikimedia\.org/wiki/(File:[^?#]+)', tags.get('image') or '')
        commons = urllib.parse.unquote(m.group(1)) if m else ''
    notable = bool(wikidata or tags.get('wikipedia'))
    return {'tipo': tipo, 'nombre': nombre[:80], 'lat': lat, 'lon': lon, 'ele': ele, 'notable': notable,
            'wikidata': wikidata if re.fullmatch(r'Q\d+', wikidata) else '',
            'commons': _norm_archivo(commons) if commons else ''}


def _norm_archivo(t):
    t = t.split(':', 1)[1] if t.lower().startswith('file:') else t
    t = t.replace('_', ' ').strip()
    return t[:1].upper() + t[1:]


def _api(url, params):
    q = urllib.parse.urlencode(params)
    for i in range(5):
        try:
            req = urllib.request.Request(f'{url}?{q}', headers={'User-Agent': UA_WIKI})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except Exception as e:
            print(f'    reintento API {i + 1}: {e}', flush=True)
            time.sleep(5 * (i + 1))
    return None


LICENCIA_LIBRE = re.compile(r'^(cc0|cc[ -]by|public domain|pd\b|pd-)', re.I)


def anadir_fotos(finales):
    por_qid = defaultdict(list)
    for p in finales:
        if not p.get('commons') and p.get('wikidata'):
            por_qid[p['wikidata']].append(p)
    qids = list(por_qid)
    for i in range(0, len(qids), 50):
        d = _api('https://www.wikidata.org/w/api.php', {
            'action': 'wbgetentities', 'ids': '|'.join(qids[i:i + 50]),
            'props': 'claims', 'format': 'json'})
        time.sleep(0.3)
        for q, ent in ((d or {}).get('entities') or {}).items():
            try:
                archivo = ent['claims']['P18'][0]['mainsnak']['datavalue']['value']
            except (KeyError, IndexError, TypeError):
                continue
            for p in por_qid.get(q, []):
                p['commons'] = _norm_archivo(archivo)
    archivos = sorted({p['commons'] for p in finales if p.get('commons')})
    info = {}
    for i in range(0, len(archivos), 50):
        d = _api('https://commons.wikimedia.org/w/api.php', {
            'action': 'query', 'titles': '|'.join('File:' + a for a in archivos[i:i + 50]),
            'prop': 'imageinfo', 'iiprop': 'extmetadata|mime',
            'iiextmetadatafilter': 'Artist|LicenseShortName', 'format': 'json', 'formatversion': '2'})
        time.sleep(0.3)
        for pg in ((d or {}).get('query') or {}).get('pages', []):
            ii = (pg.get('imageinfo') or [None])[0]
            if not ii or ii.get('mime') not in ('image/jpeg', 'image/png', 'image/webp'):
                continue
            em = ii.get('extmetadata') or {}
            lic = (em.get('LicenseShortName') or {}).get('value', '').strip()
            if not LICENCIA_LIBRE.match(lic):
                continue
            autor = re.sub(r'<[^>]+>', '', (em.get('Artist') or {}).get('value', ''))
            autor = re.sub(r'\s+', ' ', html.unescape(autor)).strip()
            info[_norm_archivo(pg['title'])] = [autor[:60], lic[:30]]
    con = 0
    for p in finales:
        a = p.get('commons')
        p['foto'] = [a, *info[a]] if a in info else None
        con += p['foto'] is not None
    print(f'  fotos del lugar: {con} de {len(finales)}', flush=True)



def leer_extracto(ruta):
    b = osmium.io.Reader(ruta, osmium.osm.osm_entity_bits.NOTHING).header().box()
    rej = Rejilla(b.bottom_left.lat, b.bottom_left.lon, b.top_right.lat, b.top_right.lon)
    candidatos, aeros = [], []
    filtro = osmium.filter.KeyFilter(
        'tourism', 'natural', 'waterway', 'man_made', 'historic', 'water',
        'landuse', 'building', 'power', 'highway', 'railway', 'aeroway',
        'military', 'amenity', 'mountain_pass')
    fp = (osmium.FileProcessor(ruta, osmium.osm.NODE | osmium.osm.WAY)
          .with_locations('flex_mem')
          .with_filter(filtro))
    for obj in fp:
        tags = obj.tags
        if obj.is_node():
            if not obj.location.valid():
                continue
            lat, lon = obj.location.lat, obj.location.lon
            tipo = tipo_de(tags)
            if tipo:
                candidatos.append(_cand(tipo, tags, lat, lon))
            if tags.get('aeroway') in AEROS:
                aeros.append((lat, lon))
            if tags.get('amenity') == 'parking':
                rej.marcar(lat, lon, B_ACCESO)
            if tags.get('amenity') == 'prison' or tags.get('landuse') == 'military':
                rej.marcar(lat, lon, B_SENSIBLE)
            continue
        try:
            coords = [(nd.location.lat, nd.location.lon) for nd in obj.nodes]
        except osmium.InvalidLocationError:
            continue
        if not coords:
            continue
        if 'building' in tags:
            c = rej.celda(*coords[0])
            if c and rej.edif[c] < 65000:
                rej.edif[c] += 1
        if tags.get('power') in ('line', 'minor_line', 'cable') and tags.get('location') != 'underground':
            rej.linea(coords, B_TENDIDO)
        hw = tags.get('highway')
        if hw in CARRETERAS:
            rej.linea(coords, B_CARRETERA | B_ACCESO)
        elif hw in ACCESOS:
            rej.linea(coords, B_ACCESO)
        if tags.get('railway') in TRENES:
            rej.linea(coords, B_TREN)
        lats = [c[0] for c in coords]
        lons = [c[1] for c in coords]
        if (tags.get('landuse') == 'military' or tags.get('amenity') == 'prison'
                or tags.get('military') in MILITAR):
            rej.caja(min(lats), min(lons), max(lats), max(lons), B_SENSIBLE)
        la, lo = sum(lats) / len(lats), sum(lons) / len(lons)
        if tags.get('amenity') == 'parking':
            rej.marcar(la, lo, B_ACCESO)
        if tags.get('aeroway') in AEROS:
            aeros.append((la, lo))
        tipo = tipo_de(tags)
        if not tipo:
            continue
        if tipo in ('lago', 'embalse'):
            diag = math.hypot((max(lats) - min(lats)) * 111320,
                              (max(lons) - min(lons)) * 111320 * math.cos(math.radians(la)))
            if diag < 200:
                continue
            la, lo = min(coords, key=lambda c: (c[0] - la) ** 2 + (c[1] - lo) ** 2)
        elif tipo == 'acantilado':
            largo = sum(math.hypot((b[0] - a[0]) * 111320,
                                   (b[1] - a[1]) * 111320 * math.cos(math.radians(a[0])))
                        for a, b in zip(coords, coords[1:]))
            if largo < 300:
                continue
            la, lo = coords[len(coords) // 2]
        candidatos.append(_cand(tipo, tags, la, lo))
    return rej, candidatos, aeros


class Terreno:
    Z = 11

    def __init__(self, cache):
        self.dir = os.path.join(cache, 'terrain', str(self.Z))
        self.lru = OrderedDict()

    def _xy(self, lat, lon):
        n = 2 ** self.Z
        x = (lon + 180) / 360 * n
        y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
        return x, y

    def _ruta(self, x, y):
        return os.path.join(self.dir, str(x), f'{y}.png')

    def descargar(self, puntos):
        faltan = set()
        for lat, lon in puntos:
            for dla, dlo in ((0, 0), (0.01, 0.013), (-0.01, -0.013), (0.01, -0.013), (-0.01, 0.013)):
                x, y = self._xy(lat + dla, lon + dlo)
                t = (int(x), int(y))
                if not os.path.exists(self._ruta(*t)):
                    faltan.add(t)
        print(f'    teselas de elevación a descargar: {len(faltan)}', flush=True)

        def una(t):
            bajar(f'https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{self.Z}/{t[0]}/{t[1]}.png',
                  self._ruta(*t), intentos=3)

        with ThreadPoolExecutor(8) as ex:
            list(ex.map(una, sorted(faltan)))

    def _tesela(self, t):
        if t in self.lru:
            self.lru.move_to_end(t)
            return self.lru[t]
        ruta = self._ruta(*t)
        arr = None
        if os.path.exists(ruta):
            try:
                img = np.asarray(Image.open(ruta).convert('RGB'), dtype=np.float32)
                arr = (img[:, :, 0] * 256 + img[:, :, 1] + img[:, :, 2] / 256 - 32768).astype(np.int16)
            except Exception:
                arr = None
        self.lru[t] = arr
        if len(self.lru) > 1500:
            self.lru.popitem(last=False)
        return arr

    def altura(self, lat, lon):
        x, y = self._xy(lat, lon)
        arr = self._tesela((int(x), int(y)))
        if arr is None:
            return None
        return float(arr[min(255, int((y - int(y)) * 256)), min(255, int((x - int(x)) * 256))])

    def entorno(self, lat, lon):
        centro = self.altura(lat, lon)
        if centro is None:
            return None
        muestras = []
        cl = max(0.2, math.cos(math.radians(lat)))
        for dist in (200, 400, 600, 800, 1000):
            for k in range(8):
                ang = k * math.pi / 4
                h = self.altura(lat + dist * math.cos(ang) / 111320,
                                lon + dist * math.sin(ang) / (111320 * cl))
                if h is not None:
                    muestras.append(h)
        if len(muestras) < 20:
            return None
        todas = muestras + [centro]
        return {
            'ele': centro,
            'relieve': max(todas) - min(todas),
            'dominancia': centro - sum(muestras) / len(muestras),
            'agua': sum(1 for h in muestras if h < 1) / len(muestras),
        }


class IndicePuntos:
    def __init__(self, puntos):
        self.cubos = defaultdict(list)
        for la, lo in puntos:
            self.cubos[(int(la * 10), int(lo * 10))].append((la, lo))

    def mas_cercano(self, lat, lon):
        best = None
        bi, bj = int(lat * 10), int(lon * 10)
        cl = math.cos(math.radians(lat))
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for la, lo in self.cubos.get((bi + di, bj + dj), ()):
                    d = math.hypot((la - lat) * 111.32, (lo - lon) * 111.32 * cl)
                    if best is None or d < best:
                        best = d
        return best


def _or(arr):
    return int(np.bitwise_or.reduce(arr.ravel())) if arr.size else 0


def puntuar(c, rej, aeros_idx, ter):
    flags = 0
    tipo = c['tipo']
    comps = {'base': BASE[tipo], 'relieve': 0, 'dominancia': 0, 'espacio': 0,
             'obstaculos': 0, 'acceso': 0, 'nombre': 4 if c['nombre'] else 0,
             'notable': 6 if c.get('notable') else 0}
    lat, lon = c['lat'], c['lon']
    v300 = rej.ventana(lat, lon, 300)
    if v300 is None:
        return None
    n_edif = int(rej.edif[v300].sum())
    bits150 = _or(rej.bits[rej.ventana(lat, lon, 150)])
    bits500 = _or(rej.bits[rej.ventana(lat, lon, 500)])
    bits1k = _or(rej.bits[rej.ventana(lat, lon, 1000)])
    v5k = rej.ventana(lat, lon, 5000)

    if n_edif == 0:
        comps['espacio'] = 15
    elif n_edif <= 5:
        comps['espacio'] = 8
    elif n_edif > 20:
        comps['espacio'] = -20
        flags |= F_URBANO

    obst = 0
    if bits150 & B_TENDIDO:
        obst -= 15
        flags |= F_TENDIDO
    if bits150 & B_CARRETERA:
        obst -= 5
        flags |= F_CARRETERA
    if bits150 & B_TREN:
        obst -= 8
        flags |= F_TREN
    if bits1k & B_SENSIBLE:
        obst -= 10
        flags |= F_SENSIBLE
    comps['obstaculos'] = obst

    if bits500 & B_ACCESO:
        comps['acceso'] = 8
    else:
        flags |= F_SIN_ACCESO

    aero_km = aeros_idx.mas_cercano(lat, lon)
    if aero_km is not None and aero_km < 3:
        flags |= F_AERO

    if int(rej.edif[v5k].sum()) == 0 and not (_or(rej.bits[v5k]) & B_ACCESO):
        flags |= F_POCO_MAPEADO

    ent = ter.entorno(lat, lon)
    if tipo == 'acantilado' and not c['nombre'] and not (ent and ent['agua'] >= 0.25):
        return None
    if ent:
        comps['relieve'] = int(min(25, max(0, ent['relieve']) / 20))
        comps['dominancia'] = int(min(10, max(0, ent['dominancia']) / 10))
        if ent['agua'] >= 0.25:
            flags |= F_AGUA
        if ent['relieve'] > 400:
            flags |= F_MONTANA
    if tipo in CON_AGUA:
        flags |= F_AGUA
    if tipo in CON_GENTE or (tipo == 'mirador' and bits500 & B_ACCESO and n_edif > 0):
        flags |= F_GENTE
    if tipo in MONTANA:
        flags |= F_MONTANA

    if ent and not (flags & F_POCO_MAPEADO):
        conf = 'A'
    elif ent or not (flags & F_POCO_MAPEADO):
        conf = 'B'
    else:
        conf = 'C'
    ele = c['ele'] if c['ele'] is not None else (ent['ele'] if ent else None)
    return {
        **c,
        'score': int(max(0, min(100, sum(comps.values())))),
        'comps': [comps[k] for k in COMPONENTES],
        'flags': flags,
        'conf': conf,
        'ele': None if ele is None else int(round(ele)),
        'relieve': None if not ent else int(round(ent['relieve'])),
        'edif': n_edif,
        'aero': None if aero_km is None else round(aero_km, 1),
    }


def fronteras(pais, cache):
    ruta = os.path.join(cache, 'ne_10m_admin_0_countries.geojson')
    if not os.path.exists(ruta):
        bajar(NE_URL, ruta)
    with open(ruta, encoding='utf-8') as f:
        ne = json.load(f)
    propios, otros = [], []
    for feat in ne['features']:
        g = shape(feat['geometry'])
        if feat['properties'].get('ISO_A2_EH') == pais:
            propios.append(g)
        else:
            otros.append(g)
    if not propios:
        raise SystemExit(f'{pais} no está en Natural Earth')
    return unary_union(propios), otros


def procesar_extracto(pais, url, geo, cache):
    nombre = url.rsplit('/', 1)[-1].replace('-latest.osm.pbf', '')
    parcial = os.path.join(cache, 'parciales', f'{pais}_{nombre}.json')
    if os.path.exists(parcial):
        with open(parcial, encoding='utf-8') as f:
            return json.load(f)
    _, cerca, otros_cerca = geo
    ruta = os.path.join(cache, 'pbf', f'{nombre}.osm.pbf')
    t0 = time.time()
    if not os.path.exists(ruta) and not bajar(url, ruta):
        raise SystemExit(f'No se pudo descargar {url}')
    print(f'  {nombre}: descargado ({os.path.getsize(ruta) >> 20} MB, {time.time() - t0:.0f} s)', flush=True)
    t0 = time.time()
    rej, candidatos, aeros = leer_extracto(ruta)
    print(f'  {nombre}: {len(candidatos)} candidatos leídos ({time.time() - t0:.0f} s)', flush=True)
    dentro = []
    for c in candidatos:
        pt = Point(c['lon'], c['lat'])
        if not cerca.contains(pt) or any(o.contains(pt) for o in otros_cerca):
            continue
        borde = pt.buffer(0.02)
        c['frontera'] = any(o.intersects(borde) for o in otros_cerca)
        dentro.append(c)

    ter = Terreno(cache)
    ter.descargar([(c['lat'], c['lon']) for c in dentro])
    aeros_idx = IndicePuntos(aeros)
    dentro.sort(key=lambda c: (int(c['lat'] * 20), int(c['lon'] * 20)))
    puntuados = []
    for c in dentro:
        p = puntuar(c, rej, aeros_idx, ter)
        if p is None:
            continue
        if c.get('frontera'):
            p['flags'] |= F_FRONTERA
        puntuados.append(p)
    del rej
    print(f'  {nombre}: {len(puntuados)} puntuados dentro de {pais}', flush=True)
    os.makedirs(os.path.dirname(parcial), exist_ok=True)
    with open(parcial, 'w', encoding='utf-8') as f:
        json.dump(puntuados, f, ensure_ascii=False)
    if os.environ.get('BORRAR_PBF') == '1':
        os.remove(ruta)
    return puntuados


def clave_tesela(lat, lon):
    return f'{math.floor(lat / TESELA)}_{math.floor(lon / TESELA)}'


def procesar(pais, umbral, cache, salida):
    print(f'== {pais} ==', flush=True)
    propio, otros = fronteras(pais, cache)
    cerca = prep(propio.buffer(0.03))
    zona = propio.buffer(0.5)
    otros_cerca = [prep(g) for g in otros if g.intersects(zona)]
    puntuados = []
    for url in extractos(pais, cache):
        puntuados.extend(procesar_extracto(pais, url, (propio, cerca, otros_cerca), cache))

    celdas = {}
    for p in sorted(puntuados, key=lambda p: -p['score']):
        k = (int(p['lat'] / 0.003), int(p['lon'] / 0.004))
        if k in celdas:
            ya = celdas[k]
            if p['tipo'] not in ya['tipos']:
                ya['tipos'].append(p['tipo'])
            if not ya['nombre'] and p['nombre']:
                ya['nombre'] = p['nombre']
            for k in ('wikidata', 'commons'):
                if not ya.get(k) and p.get(k):
                    ya[k] = p[k]
            continue
        p['tipos'] = [p['tipo']]
        celdas[k] = p
    finales = sorted((p for p in celdas.values() if p['score'] >= umbral), key=lambda p: -p['score'])
    anadir_fotos(finales)

    hoy = date.today().isoformat()
    teselas = defaultdict(list)
    for p in finales:
        teselas[clave_tesela(p['lat'], p['lon'])].append([
            round(p['lat'], 5), round(p['lon'], 5),
            [TIPOS.index(t) for t in p['tipos']],
            p['score'], p['nombre'], p['ele'], p['relieve'], p['flags'],
            p['conf'], p['comps'], p['edif'], p['aero'], p.get('foto'),
        ])
    dir_pais = os.path.join(salida, pais)
    os.makedirs(dir_pais, exist_ok=True)
    for k, filas in teselas.items():
        with open(os.path.join(dir_pais, f'{k}.json'), 'w', encoding='utf-8') as f:
            json.dump({'v': 1, 'pais': pais, 'c': filas}, f, ensure_ascii=False, separators=(',', ':'))
    lats = [p['lat'] for p in finales]
    lons = [p['lon'] for p in finales]
    meta = {
        'pais': pais, 'n': len(finales), 'generado': hoy, 'umbral': umbral,
        'bbox': [round(min(lats), 4), round(min(lons), 4), round(max(lats), 4), round(max(lons), 4)] if finales else None,
        'teselas': sorted(teselas),
    }
    with open(os.path.join(dir_pais, 'meta.json'), 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False)
    tam = sum(os.path.getsize(os.path.join(dir_pais, x)) for x in os.listdir(dir_pais))
    print(f'  {pais}: {len(finales)} lugares en {len(teselas)} teselas, {tam / 1024:.0f} KB', flush=True)


def ensamblar(salida, previo, version):
    paises = {}
    for pais in PAISES:
        meta_nueva = os.path.join(salida, pais, 'meta.json')
        meta_prev = os.path.join(previo, pais, 'meta.json') if previo else None
        if not os.path.exists(meta_nueva) and meta_prev and os.path.exists(meta_prev):
            shutil.copytree(os.path.join(previo, pais), os.path.join(salida, pais), dirs_exist_ok=True)
            print(f'{pais}: se conserva la versión anterior', flush=True)
        if os.path.exists(meta_nueva):
            with open(meta_nueva, encoding='utf-8') as f:
                paises[pais] = json.load(f)
    indice = {
        'v': 1,
        'version': version,
        'publicado': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'tesela': TESELA,
        'tipos': TIPOS,
        'campos': CAMPOS,
        'componentes': COMPONENTES,
        'paises': paises,
        'fuentes': [
            '© OpenStreetMap contributors (ODbL 1.0), extractos de Geofabrik',
            'Elevación: Mapzen Terrain Tiles en AWS Open Data (SRTM, GMTED, ETOPO1, EU-DEM © Copernicus y otras fuentes)',
            'Fronteras: Natural Earth (dominio público)',
            'Fotos: Wikimedia Commons (solo licencias libres; autor y licencia en cada foto)',
        ],
        'licenciaDatos': 'ODbL 1.0 (base de datos derivada de OpenStreetMap)',
    }
    with open(os.path.join(salida, 'indice.json'), 'w', encoding='utf-8') as f:
        json.dump(indice, f, ensure_ascii=False, separators=(',', ':'))
    with open(os.path.join(salida, '.nojekyll'), 'w') as f:
        f.write('')
    print(json.dumps({p: m['n'] for p, m in paises.items()}), flush=True)


def opcion(nombre, defecto=None):
    for a in sys.argv[1:]:
        if a.startswith(f'--{nombre}='):
            return a.split('=', 1)[1]
    return defecto


if __name__ == '__main__':
    aqui = os.path.dirname(os.path.abspath(__file__))
    cache = opcion('cache', os.path.join(aqui, 'cache'))
    salida = opcion('salida', os.path.join(aqui, 'salida'))
    if '--ensamblar' in sys.argv:
        ensamblar(salida, opcion('previo'), opcion('version', date.today().isoformat()))
        sys.exit(0)
    umbral = int(opcion('umbral', '45'))
    for p in [a for a in sys.argv[1:] if not a.startswith('--')] or PAISES:
        try:
            procesar(p, umbral, cache, salida)
        except BaseException as e:
            print(f'::error::{p}: {e!r}', flush=True)
            raise
