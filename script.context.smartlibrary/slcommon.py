# -*- coding: utf-8 -*-
"""Smart Library — nucleo comun.

Todo lo que comparten el servicio (service.py) y el menu contextual
(context_menu.py): rutas, JSON-RPC con timeout y cortacircuitos, metadatos con
bloqueo y fusion, enlaces duraderos de Amazon, .nfo, .strm y utilidades de
titulos/temporadas/episodios.

v6.15.0 — se saca aqui lo que estaba duplicado en los dos ficheros (y que habia
empezado a separarse: el menu contextual seguia con el actualizador viejo).
"""

import json
import os
import re
import threading
import time

import xbmc
import xbmcaddon
import xbmcvfs

ADDON_ID = "script.context.smartlibrary"
LOG_TAG = "[SmartLibrary]"

ADDON_DATA = xbmcvfs.translatePath(
    "special://profile/addon_data/script.context.smartlibrary/")
LIB_BASE = os.path.join(ADDON_DATA, "Library/")
TVSHOWS_DIR = os.path.join(LIB_BASE, "TVShows/")
MOVIES_DIR = os.path.join(LIB_BASE, "Movies/")
METADATA_FILE = os.path.join(ADDON_DATA, "metadata.json")
SOURCES_FILE = xbmcvfs.translatePath("special://profile/sources.xml")

try:
    ADDON_VERSION = xbmcaddon.Addon(ADDON_ID).getAddonInfo("version")
except Exception:                                          # noqa: BLE001
    ADDON_VERSION = "?"

AMZ_ADDON = "plugin.video.amazon-test"
AMZ_PLUGIN = "plugin://plugin.video.amazon-test/"
AMZ_SEARCH = AMZ_PLUGIN + "?mode=Search&searchstring="
GUID_MARK = "amzn1.dv.gti."

CALL_TIMEOUT = 30            # segundos maximos por llamada al plugin
MAX_RETRIES = 2              # intentos por directorio (antes 1 = sin reintentos)
RETRY_WAIT = 2               # segundos entre intentos
MAX_FALLOS_FUENTE = 2        # timeouts por add-on antes de saltarlo en esta pasada

# ── Registro ──────────────────────────────────────────────────────────────────

def log(msg, level=None):
    """Escribe en kodi.log. level=None -> INFO; los fallos van en WARNING."""
    xbmc.log("%s %s" % (LOG_TAG, msg),
             xbmc.LOGINFO if level is None else level)


def log_aviso(msg):
    log(msg, xbmc.LOGWARNING)


def log_error(msg):
    log(msg, xbmc.LOGERROR)


# ── Titulos, temporadas y episodios ───────────────────────────────────────────

SEASON_PATTERNS = [
    r'(?:temporada|season|temp)\s*(\d+)',
    r'(\d+)\s*[aªoº°]?\s*(?:temporada|season|temp)\b',
    r'\b(\d{1,2})[xX]\d{2,3}\b',
    r'(?<![A-Za-z])T(\d{1,2})(?!\d)',
    r'(?<![A-Za-z])S(\d{1,2})(?!\d)',
]
EPISODE_PATTERNS = [
    r'[Ss]\d{1,2}[Ee](\d{1,3})',
    r'\d{1,2}[xX](\d{2,3})',
    r'\b(?:ep(?:isodio)?\.?\s*)(\d+)',
    r'\b(?:cap(?:[íi]tulo)?\.?\s*)(\d+)',
]
PROMO_KEYWORDS = re.compile(
    r'\b(trailer|teaser|adelanto|avance|promo|clip|preview|featurette|'
    r'making.?of|behind.the.scenes|extra|bonus)\b',
    re.IGNORECASE
)


def strip_tags(text):
    """Quita etiquetas de Kodi ([COLOR ...], [B], [I], [CR])."""
    return re.sub(r'(?i)\[/?(?:color|b|i|cr)[^\]]*\]', '', text or '').strip()


def sanitize(name):
    """Nombre valido de fichero/carpeta."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', name or '')
    return re.sub(r'\s+', ' ', name).strip(' .')


def norm_title(text):
    """Normaliza un titulo para comparar: minusculas, sin acentos ni simbolos."""
    s = (text or '').lower()
    for a, b in (('á', 'a'), ('à', 'a'), ('ä', 'a'), ('â', 'a'), ('ã', 'a'),
                 ('é', 'e'), ('è', 'e'), ('ë', 'e'), ('ê', 'e'),
                 ('í', 'i'), ('ì', 'i'), ('ï', 'i'), ('î', 'i'),
                 ('ó', 'o'), ('ò', 'o'), ('ö', 'o'), ('ô', 'o'), ('õ', 'o'),
                 ('ú', 'u'), ('ù', 'u'), ('ü', 'u'), ('û', 'u'),
                 ('ñ', 'n'), ('ç', 'c')):
        s = s.replace(a, b)
    return re.sub(r'[^a-z0-9]+', '', s)


def season_number(label_or_path):
    text = label_or_path or ''
    for pat in SEASON_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    return None


def episode_number(ep, fallback_idx):
    n = ep.get('episode', -1)
    if isinstance(n, int) and n > 0:
        return n
    for field in (ep.get('label', ''), ep.get('file', '')):
        for pat in EPISODE_PATTERNS:
            m = re.search(pat, field or '', re.IGNORECASE)
            if m:
                try:
                    return int(m.group(1))
                except ValueError:
                    pass
    return fallback_idx + 1


def numerar_episodios(episodes):
    """[(ep, numero)] sin numeros repetidos.

    Si dos episodios caen en el mismo numero (el add-on no da numero y se
    numera por posicion, o un capitulo doble), el segundo coge el siguiente
    libre: antes los dos escribian el MISMO .strm y uno desaparecia.
    """
    usados = set()
    out = []
    for i, ep in enumerate(episodes):
        n = episode_number(ep, i)
        while n in usados:
            n += 1
        usados.add(n)
        out.append((ep, n))
    return out


def episode_title(ep, e_num):
    """Titulo limpio del episodio: '3. Adar' -> 'Adar' (sin etiquetas de color)."""
    raw = strip_tags(ep.get('label') or '')
    raw = re.sub(r'^\s*\d+\s*[\.\)\-:]\s*', '', raw)
    return raw or ("Capitulo %d" % e_num)


def is_promo(label):
    return bool(PROMO_KEYWORDS.search(strip_tags(label or '')))


# Palabras que delatan un bloque que NO es una temporada. Se buscan como
# palabra completa (antes era subcadena: 'extra' casaba con 'extraterrestre').
_EXTRA_RE = re.compile(
    r'\b(ova|oad|especial|especiales|special|specials|recap|recaps|resumen|'
    r'pelicula|peliculas|movie|movies|avance|avances|trailer|trailers|'
    r'preview|extras?|bonus)\b', re.IGNORECASE)


def es_extra(etiqueta):
    """True para OVAs, especiales, recaps, peliculas y avances (no son temporada)."""
    t = strip_tags(etiqueta or '')
    if not t:
        return False
    return bool(_EXTRA_RE.search(t))


# ── Directorios ───────────────────────────────────────────────────────────────

def dir_exists(path):
    """True si la carpeta existe.

    OJO: en este Kodi xbmcvfs.exists() devuelve False para carpetas sin barra
    final, asi que se comprueban las dos formas (y os.path.isdir primero).
    """
    p = path or ''
    if not p:
        return False
    if os.path.isdir(p):
        return True
    return bool(xbmcvfs.exists(p.rstrip('/\\') + '/'))


def ensure_dir(path):
    if dir_exists(path):
        return True
    try:
        return bool(xbmcvfs.mkdirs(path))
    except Exception as exc:                               # noqa: BLE001
        log_aviso("no se pudo crear la carpeta %s: %s" % (path, exc))
        return False


# ── JSON-RPC con timeout y cortacircuitos ─────────────────────────────────────

_fallos_fuente = {}
_ultimo_fallo = {}


def fuente_de(path):
    """'plugin.video.movistarplus' a partir de 'plugin://plugin.video.movistarplus/...'."""
    p = path or ''
    if p.startswith('plugin://'):
        return p[len('plugin://'):].split('/')[0]
    return ''


def reset_cortacircuitos():
    """Se llama al empezar cada pasada: los timeouts no se acumulan entre pasadas."""
    _fallos_fuente.clear()
    _ultimo_fallo.clear()


def fuente_bloqueada(path):
    f = fuente_de(path)
    return bool(f) and _fallos_fuente.get(f, 0) >= MAX_FALLOS_FUENTE


def fallos_por_fuente():
    return dict(_fallos_fuente)


def rpc_once(payload, timeout=CALL_TIMEOUT):
    """Ejecuta una llamada JSON-RPC en un hilo, con timeout.

    Devuelve el 'result' o None. Si el plugin se cuelga, no bloquea el
    servicio; el fallo se cuenta por add-on y a la MAX_FALLOS_FUENTE llamadas
    ese add-on se salta hasta la siguiente pasada.
    """
    box = {}

    def worker():
        try:
            box['res'] = json.loads(xbmc.executeJSONRPC(json.dumps(payload)))
        except Exception as exc:                           # noqa: BLE001
            box['err'] = str(exc)

    t = threading.Thread(target=worker)
    t.daemon = True
    t.start()
    t.join(timeout)
    destino = str((payload.get('params') or {}).get('directory', ''))
    if t.is_alive():
        log_aviso("aviso: %s sin respuesta en %ss — %s" %
                  (payload.get('method'), timeout, destino[:70]))
        f = fuente_de(destino)
        if f:
            _fallos_fuente[f] = _fallos_fuente.get(f, 0) + 1
            _ultimo_fallo[f] = payload.get('method')
            if _fallos_fuente[f] == MAX_FALLOS_FUENTE:
                log_aviso("  %s: %d cuelgue(s), se salta en esta pasada" %
                          (f, _fallos_fuente[f]))
        return None
    if 'err' in box:
        log_aviso("excepcion JSON-RPC: %s" % box['err'])
        return None
    res = box.get('res') or {}
    if res.get('error'):
        log_aviso("error JSON-RPC en %s: %s" %
                  (payload.get('method'), json.dumps(res['error'])[:200]))
        return None
    return res.get('result')


def list_dir(path):
    """Lista un directorio de plugin probando media 'video' y 'files', con reintentos."""
    if not path:
        return []
    if fuente_bloqueada(path):
        return []
    for attempt in range(MAX_RETRIES):
        for media in ("video", "files"):
            result = rpc_once({
                "jsonrpc": "2.0", "method": "Files.GetDirectory",
                "params": {"directory": path, "media": media,
                           "properties": ["season", "episode", "title",
                                          "showtitle", "file"]},
                "id": 1,
            })
            files = (result or {}).get('files') or []
            if files:
                return files
            if fuente_bloqueada(path):
                return []
        if attempt < MAX_RETRIES - 1:
            time.sleep(RETRY_WAIT * (attempt + 1))
    return []


def scan_library(path=None):
    """Escanea la biblioteca de video del directorio indicado (o de las series)."""
    for d in ([path] if path else [TVSHOWS_DIR, MOVIES_DIR]):
        if not d or not dir_exists(d):
            continue
        log("Escaneando libreria: %s" % d)
        rpc_once({
            "jsonrpc": "2.0", "method": "VideoLibrary.Scan",
            "params": {"directory": d, "showdialogs": False}, "id": 1,
        }, timeout=15)


# ── Metadatos: bloqueo, relectura y fusion ────────────────────────────────────
# El servicio y el menu guardan metadata.json ENTERO. Si coinciden, el segundo
# pisaba lo que el primero acababa de escribir y la serie desaparecia sin
# rastro. Ahora se bloquea, se relee, se fusiona y se sustituye de golpe.

def load_metadata():
    if not xbmcvfs.exists(METADATA_FILE):
        return {"tvshows": {}, "movies": {}}
    try:
        with open(METADATA_FILE, "r", encoding="utf-8") as f:
            meta = json.loads(f.read())
        return meta if isinstance(meta, dict) else {"tvshows": {}, "movies": {}}
    except Exception as exc:                               # noqa: BLE001
        log_aviso("load_metadata error: %s" % exc)
        return {"tvshows": {}, "movies": {}}


def _meta_lock():
    import fcntl
    fd = open(METADATA_FILE + ".lock", "a+")
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def _read_meta_file():
    try:
        with open(METADATA_FILE, "r", encoding="utf-8") as f:
            return json.loads(f.read())
    except Exception:                                      # noqa: BLE001
        return None


def _merge_meta(disco, mio):
    """Fusiona la copia del disco con la nuestra sin perder entradas."""
    if not isinstance(disco, dict) or not isinstance(mio, dict):
        return mio
    disco_borrados = list(disco.get("removed_series") or [])
    mio_borrados = list(mio.get("removed_series") or [])
    disco_borrados_norm = {norm_title(x) for x in disco_borrados}
    mio_borrados_norm = {norm_title(x) for x in mio_borrados}
    nuevos_borrados = mio_borrados_norm - disco_borrados_norm
    borrados_por_otro = disco_borrados_norm - mio_borrados_norm

    out = {}
    for clave in ("tvshows", "movies"):
        merged = {}
        for nombre, valor in (disco.get(clave) or {}).items():
            if norm_title(nombre) in nuevos_borrados:
                continue                      # lo he borrado yo en esta operacion
            merged[nombre] = valor
        for nombre, valor in (mio.get(clave) or {}).items():
            if norm_title(nombre) in borrados_por_otro:
                continue                      # otro proceso lo borro: no resucitarlo
            if isinstance(valor, dict) and isinstance(merged.get(nombre), dict):
                sub = dict(merged[nombre])
                sub.update(valor)
                merged[nombre] = sub
            else:
                merged[nombre] = valor
        out[clave] = merged
    # Una serie que esta en tvshows NO puede estar en removed_series: si esta en
    # las dos es que se borro y se volvio a anadir (antes quedaba bloqueada para
    # siempre). Se limpia aqui para que la marca no resucite al fusionar.
    claves_vivas = {norm_title(n) for n in out["tvshows"]}
    out["removed_series"] = [x for x in dict.fromkeys(disco_borrados + mio_borrados)
                             if norm_title(x) not in claves_vivas]
    # paginas de serie descubiertas: se fusionan las dos (gana lo mio)
    paginas = {}
    for origen in (disco.get("paginas") or {}, mio.get("paginas") or {}):
        if isinstance(origen, dict):
            paginas.update(origen)
    if paginas:
        out["paginas"] = paginas
    for k, v in list(disco.items()) + list(mio.items()):
        if k not in out:
            out[k] = v
    return out


def save_metadata(meta):
    lock = None
    try:
        ensure_dir(ADDON_DATA)
        lock = _meta_lock()
        en_disco = _read_meta_file()
        if en_disco:
            antes = (len(en_disco.get("tvshows", {})), len(en_disco.get("movies", {})))
            meta = _merge_meta(en_disco, meta)
            ahora = (len(meta.get("tvshows", {})), len(meta.get("movies", {})))
            if ahora != antes:
                log("Metadata fusionado con el disco: %s -> %s series/pelis" % (antes, ahora))
        content = json.dumps(meta, ensure_ascii=False, indent=2)
        tmp = METADATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, METADATA_FILE)
        log("Metadata guardado (%d bytes)" % len(content))
    except Exception as e:                                 # noqa: BLE001
        log_error("ERROR guardando metadata: %s" % e)
    finally:
        if lock:
            lock.close()


def marcar_eliminada(meta, nombre):
    rem = list(meta.get("removed_series") or [])
    if nombre not in rem:
        rem.append(nombre)
    meta["removed_series"] = rem


def desmarcar_eliminada(meta, nombre):
    """Quita la serie de removed_series (se ha vuelto a anadir).

    Antes no se hacia y la serie quedaba bloqueada para siempre: el servicio
    salta toda serie cuyo titulo normalizado este en removed_series.
    """
    rem = list(meta.get("removed_series") or [])
    n = norm_title(nombre)
    fuera = [x for x in rem if norm_title(x) != n]
    if len(fuera) != len(rem):
        meta["removed_series"] = fuera
        return True
    return False


# ── Fuentes (sources.xml) ─────────────────────────────────────────────────────

def _xml_escape(text):
    return (text.replace('&', '&amp;').replace('<', '&lt;')
                .replace('>', '&gt;').replace('"', '&quot;'))


def ensure_source(path, name):
    """Anade la carpeta como fuente de video si no esta ya (por ruta exacta)."""
    try:
        if not xbmcvfs.exists(SOURCES_FILE):
            xml = '<?xml version="1.0" encoding="utf-8"?>\n<sources>\n</sources>'
        else:
            with xbmcvfs.File(SOURCES_FILE, 'r') as f:
                xml = f.read()

        for cand in (path, path.rstrip('/\\')):
            if ('>%s<' % _xml_escape(cand)) in xml:
                return

        log("Anadiendo fuente: %s" % name)
        block = ('\n        <source>\n'
                 '            <name>%s</name>\n'
                 '            <path pathversion="1">%s</path>\n'
                 '            <allowsharing>true</allowsharing>\n'
                 '        </source>' % (_xml_escape(name), _xml_escape(path)))

        if '</video>' in xml:
            xml = xml.replace('</video>', block + '\n    </video>', 1)
        else:
            xml = xml.replace(
                '</sources>',
                '\n    <video>\n        <default pathversion="1"></default>'
                + block + '\n    </video>\n</sources>')

        with xbmcvfs.File(SOURCES_FILE, 'w') as f:
            f.write(xml)
        log("Fuente anadida OK: %s" % path)
    except Exception as exc:                               # noqa: BLE001
        log_aviso("ensure_source error: %s" % exc)


def ensure_library_sources():
    ensure_dir(TVSHOWS_DIR)
    ensure_dir(MOVIES_DIR)
    ensure_source(TVSHOWS_DIR, "Smart Library – Series")
    ensure_source(MOVIES_DIR, "Smart Library – Películas")


# ── Enlaces de Amazon: GTI -> rama Watchlist (duradera) ───────────────────────

_AMAZON_VD_DIR = xbmcvfs.translatePath(
    "special://profile/addon_data/plugin.video.amazon-test/")
_pv_videodata = None


def amazon_videodata(reset=False):
    """Cache gti -> info de videoCache.db.

    `reset=True` al empezar cada pasada: antes se cargaba una vez y el servicio
    se quedaba con una cache vieja toda la sesion, asi que lo anadido despues
    se normalizaba contra datos que ya no estaban.
    """
    global _pv_videodata
    if reset:
        _pv_videodata = None
    if _pv_videodata is not None:
        return _pv_videodata
    _pv_videodata = {}
    try:
        import glob as _glob
        for db in sorted(_glob.glob(os.path.join(_AMAZON_VD_DIR, 'videoCache.db')),
                         key=os.path.getmtime, reverse=True):
            try:
                import sqlite3
                con = sqlite3.connect('file:%s?mode=ro' % db, uri=True)
                for gti, js in con.execute("select gti, data_json from videodata"):
                    try:
                        _pv_videodata[gti] = json.loads(js)
                    except ValueError:
                        pass
                con.close()
                log("videoCache.db: %d GTIs en cache" % len(_pv_videodata))
                break
            except Exception as e:                         # noqa: BLE001
                log_aviso("videoCache.db ilegible (%s): %s" %
                          (os.path.basename(db), e))
    except Exception as e:                                 # noqa: BLE001
        log_aviso("No se pudo leer videoCache.db: %s" % e)
    if not _pv_videodata:
        try:
            import glob as _glob
            for path in sorted(_glob.glob(os.path.join(_AMAZON_VD_DIR, 'PVVideoData*')),
                               key=os.path.getmtime, reverse=True):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        _pv_videodata = json.load(f)
                    break
                except Exception:                          # noqa: BLE001
                    pass
        except Exception:                                  # noqa: BLE001
            pass
    return _pv_videodata


def amazon_watchlist_url(series_gti, season_gti):
    return (AMZ_PLUGIN + "pv/browse/root/Watchlist/watchlist/tv/%s/%s"
            % (series_gti, season_gti))


def normalize_amazon_url(url):
    """Enlace duradero de Amazon a partir de uno que caduca (buscador o detail).

    Temporada -> rama Watchlist (serie/temporada por GTI).
    Pelicula  -> enlace directo de reproduccion (no depende del catalogo).
    Si no hay nada que arreglar, o no se puede resolver, devuelve la url igual.
    """
    if not url or 'plugin.video.amazon-test' not in url:
        return url
    if '/pv/browse/root/Watchlist/' in url:
        return url
    if 'mode=PlayVideo' in url:
        return url
    gtis = re.findall(r'amzn1\.dv\.gti\.[0-9a-fA-F-]+', url)
    if not gtis:
        return url
    vd = amazon_videodata()
    series = season = movie = None
    for gti in reversed(gtis):
        info = vd.get(gti)
        if not info:
            continue
        mt = ((info.get('metadata') or {}).get('videometa') or {}).get('mediatype')
        if mt == 'season' and not season:
            season = gti
            series = info.get('parent') or series
        elif mt == 'tvshow' and not series:
            series = gti
        elif mt == 'movie' and not movie:
            movie = (gti, info.get('title') or '')
    if series and season:
        return amazon_watchlist_url(series, season)
    if movie:
        from urllib.parse import quote_plus
        return (AMZ_PLUGIN + "?asin=%s&mode=PlayVideo&name=%s"
                "&adult=0&trailer=0&selbitrate=0"
                % (movie[0], quote_plus(movie[1])))
    log("  no se pudo normalizar el enlace de Amazon: %s" % url[:70])
    return url


def is_amazon(path):
    """True solo si la ruta es del add-on de Amazon (no por llevar 'amazon' dentro)."""
    p = (path or '').lower()
    return p.startswith(AMZ_PLUGIN) or ('plugin://%s/' % AMZ_ADDON) in p


# ── .nfo ──────────────────────────────────────────────────────────────────────

def write_episode_nfo(show_dir, show, s_num, e_num, title):
    """Escribe el .nfo del episodio si falta o si cambio el titulo.

    Con el .nfo junto al .strm, Kodi da el episodio por bueno y no consulta el
    buscador de internet (que descarta capitulos de temporadas que no conoce).
    """
    nfo = os.path.join(show_dir, "%s S%02dE%02d.nfo" % (show, s_num, e_num))
    content = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<episodedetails>\n'
        '  <title>%s</title>\n'
        '  <season>%d</season>\n'
        '  <episode>%d</episode>\n'
        '</episodedetails>\n' % (_xml_escape(title), s_num, e_num)
    )
    try:
        if xbmcvfs.exists(nfo):
            with xbmcvfs.File(nfo, 'r') as f:
                if f.read() == content:
                    return False
        with xbmcvfs.File(nfo, 'w') as f:
            f.write(content)
        return True
    except Exception as exc:                               # noqa: BLE001
        log_aviso("  error escribiendo nfo %s: %s" % (nfo, exc))
        return False


def write_tvshow_nfo(show_dir, show, year=''):
    """tvshow.nfo minimo para que Kodi anada la serie aunque el buscador falle."""
    nfo = os.path.join(show_dir, "tvshow.nfo")
    if xbmcvfs.exists(nfo):
        return False
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
             '<tvshow>',
             '  <title>%s</title>' % _xml_escape(show)]
    if year:
        lines.append('  <year>%s</year>' % _xml_escape(str(year)))
    lines.append('</tvshow>')
    try:
        with xbmcvfs.File(nfo, 'w') as f:
            f.write("\n".join(lines) + "\n")
        log("Escrito tvshow.nfo: %s" % nfo)
        return True
    except Exception as exc:                               # noqa: BLE001
        log_aviso("  error escribiendo tvshow.nfo: %s" % exc)
        return False


YEAR_RE = re.compile(r'\((\d{4})\)\s*$')


def year_from_title(title):
    """Separa el anio del final: 'Godzilla (1984)' -> ('Godzilla', 1984)."""
    text = (title or '').strip()
    m = YEAR_RE.search(text)
    if not m:
        return text, None
    return text[:m.start()].strip(), int(m.group(1))


def write_movie_nfo(movie_dir, title):
    """Escribe el .nfo de la pelicula si falta o si cambio."""
    name, year = year_from_title(title)
    nfo = os.path.join(movie_dir, "%s.nfo" % title)
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
             '<movie>',
             '  <title>%s</title>' % _xml_escape(name)]
    if year:
        lines.append('  <year>%d</year>' % year)
    lines.append('</movie>')
    content = "\n".join(lines) + "\n"
    try:
        if not dir_exists(movie_dir):
            return False
        if os.path.isfile(nfo):
            with open(nfo, 'r', encoding='utf-8') as f:
                if f.read() == content:
                    return False
        with open(nfo, 'w', encoding='utf-8') as f:
            f.write(content)
        log("  + nfo pelicula: %s" % os.path.basename(nfo))
        try:
            os.utime(movie_dir, None)
        except Exception:                                  # noqa: BLE001
            pass
        return True
    except Exception as exc:                               # noqa: BLE001
        log_aviso("  error escribiendo nfo de pelicula %s: %s" % (nfo, exc))
        return False


# ── Paginas de serie (temporadas nuevas en fuentes que no son Amazon) ─────────

PARAM_TEMPORADA = ('season', 'season_number', 'seasonid', 'season_id',
                   'temporada', 'temp')
ACCION_TEMPORADA = ('season', 'temporada', 'episodes', 'episodios')
NIVELES_PADRE = 3            # cuantos tramos de ruta se prueban hacia arriba

# Add-ons con buscador propio: (trozo de ruta, plantilla de busqueda por titulo)
BUSCADORES = (
    ('plugin.video.movistarplus',
     'plugin://plugin.video.movistarplus/?action=search&search_term='),
)


def padres_de_temporada(path):
    """[(tipo, nivel, url)] candidatos a pagina-SERIE de una ruta de temporada."""
    cands = []
    p = (path or '').strip()
    if not p:
        return cands
    base, sep, query = p.partition('?')
    if sep:
        trozos = [t for t in query.split('&') if t]
        sin_temp = []
        quitado = False
        tiene_temp = False
        for kv in trozos:
            k, _, v = kv.partition('=')
            if k.lower() in PARAM_TEMPORADA:
                quitado = True
                tiene_temp = True
                continue
            sin_temp.append(kv)
        con_series = []
        cambiado = False
        for kv in sin_temp:
            k, _, v = kv.partition('=')
            if k.lower() == 'action' and v.lower() in ACCION_TEMPORADA:
                # En estas rutas el `id` suele ser el de la TEMPORADA
                # ("action=season&id=4248311", Movistar+): cambiar `action` a
                # `series` pide una serie que no existe.
                if not tiene_temp:
                    cambiado = False
                    con_series = []
                    break
                kv = k + '=series'
                cambiado = True
            con_series.append(kv)
        for lista, aplica in ((sin_temp, quitado), (con_series, cambiado)):
            if not aplica:
                continue
            q = '&'.join(lista)
            cand = (base + '?' + q) if q else base
            if cand and cand != p and cand not in [c[2] for c in cands]:
                cands.append(('padre-query', 0, cand))
    else:
        limpio = p.rstrip('/')
        resto = limpio[len('plugin://'):] if limpio.startswith('plugin://') else limpio
        for nivel in range(1, NIVELES_PADRE + 1):
            if resto.count('/') < nivel:
                break
            padre = limpio
            for _ in range(nivel):
                padre = padre.rsplit('/', 1)[0]
            for cand in (padre, padre + '/'):
                if cand and cand.rstrip('/') != limpio and cand not in [
                        c[2] for c in cands]:
                    cands.append(('padre', nivel, cand))
    return cands


def temporadas_en_items(items, prioridad='prop'):
    """{n: [rutas]} de una pagina; {} si esa pagina no parece de temporadas."""
    halladas = {}
    for it in items or []:
        if it.get('filetype') != 'directory':
            continue
        ruta = it.get('file') or ''
        if es_extra(it.get('label')):
            continue
        prop = None
        try:
            prop = int(it.get('season'))
        except (TypeError, ValueError):
            prop = None
        if prop is not None and not 1 <= prop <= 99:
            prop = None
        texto = season_number(it.get('label')) or season_number(ruta)
        if texto is not None and not 1 <= texto <= 99:
            texto = None
        if prioridad == 'prop':
            n = prop if prop is not None else texto
        else:
            n = texto if texto is not None else prop
        if n is None:
            continue
        halladas.setdefault(n, [])
        if ruta and ruta not in halladas[n]:
            halladas[n].append(ruta)
    return halladas


def _mismo_tramo(a, b):
    """Compara rutas tramo a tramo (con 'season/1' y 'season/10' NO se confunden)."""
    ta = [x for x in (a or '').split('/') if x]
    tb = [x for x in (b or '').split('/') if x]
    n = min(len(ta), len(tb))
    return ta[:n] == tb[:n]


def compatible(a, b):
    """Dos rutas de la misma temporada (una guardada y otra recien leida)."""
    if not a or not b:
        return False
    return a == b or _mismo_tramo(a, b)


def puntos_pagina(halladas, guardadas):
    """Cuantas temporadas guardadas reconoce esta pagina, con su misma ruta."""
    puntos = 0
    for n, rutas in (halladas or {}).items():
        ref = (guardadas or {}).get(n)
        if not ref:
            continue
        if any(compatible(r, ref) for r in rutas):
            puntos += 1
    return puntos


def prefijo_comun(a, b):
    n = 0
    for x, y in zip(a or '', b or ''):
        if x != y:
            break
        n += 1
    return n


def mejor_variante(rutas, referencia):
    """De varias rutas de la misma temporada, la que mas se parece a las guardadas."""
    def puntos(r):
        if not referencia:
            return 0
        return max(prefijo_comun(r, s) for s in referencia)
    validas = [r for r in rutas if r]
    if not validas:
        return None
    return max(validas, key=puntos)
