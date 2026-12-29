import sys, xbmc, xbmcgui, xbmcvfs, os, json, re, threading, shutil

ADDON_DATA   = xbmcvfs.translatePath("special://profile/addon_data/script.context.smartlibrary/")
LIB_BASE     = os.path.join(ADDON_DATA, "Library/")
TVSHOWS_DIR  = os.path.join(LIB_BASE, "TVShows/")
MOVIES_DIR   = os.path.join(LIB_BASE, "Movies/")
METADATA_FILE = os.path.join(ADDON_DATA, "metadata.json")
LOG_TAG      = "[SmartLibrary]"
ADDON_ID     = "script.context.smartlibrary"

SEASON_PATTERNS = [
    r'(\d+)\s*[aªoº°]?\s*(?:temporada|season|temp)\b',
    r'(?:temporada|season|temp)\s*(\d+)',
    r'(?<![A-Za-z])T(\d{1,2})(?!\d)',
    r'(?<![A-Za-z])S(\d{1,2})(?!\d)',
    r'\b(\d{1,2})[xX]\d{2}\b',
]
EPISODE_PATTERNS = [
    r'[Ss]\d{1,2}[Ee](\d{1,3})',
    r'\d{1,2}[xX](\d{2,3})',
    r'\b(?:ep(?:isodio)?\.?\s*)(\d+)',
    r'\b(?:cap(?:[íi]tulo)?\.?\s*)(\d+)',
]
PROMO_KEYWORDS = re.compile(
    r'\b(trailer|teaser|adelanto|avance|promo|clip|preview|featurette|making.?of|behind.the.scenes|extra|bonus)\b',
    re.IGNORECASE
)


# ── Utilidades ────────────────────────────────────────────────────────────────

def log(msg):
    xbmc.log(f"{LOG_TAG} {msg}", xbmc.LOGINFO)

def scan_library(path=None):
    """Escanea la raíz de TVShows o Movies según el path indicado."""
    target = path or TVSHOWS_DIR
    req = json.dumps({
        "jsonrpc": "2.0", "method": "VideoLibrary.Scan",
        "params": {"directory": target, "showdialogs": False}, "id": 1
    })
    xbmc.executeJSONRPC(req)

def notify_service():
    """Notifica al servicio que hay datos nuevos para que compruebe de inmediato."""
    xbmc.executebuiltin(f'NotifyAll({ADDON_ID},{ADDON_ID}.Updated,"")')

def sanitize(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '', name)
    return re.sub(r'\s+', ' ', name).strip(' .')

def strip_tags(text):
    return re.sub(r'(?i)\[/?(?:color|b|i|cr)[^\]]*\]', '', text).strip()

def find_season(text):
    for pat in SEASON_PATTERNS:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1)), m.start()
            except (IndexError, ValueError):
                continue
    return None, None

def extract_show_and_season(label):
    clean = strip_tags(label)
    s_num, s_pos = find_season(clean)
    raw = clean[:s_pos] if s_pos is not None else clean
    # Eliminar corchetes anidados [...]
    while '[' in raw and ']' in raw:
        raw = re.sub(r'\[[^\[\]]*\]', '', raw)
    # Eliminar parentesis anidados (...)
    while '(' in raw and ')' in raw:
        raw = re.sub(r'\([^()]*\)', '', raw)
    # Eliminar corchetes/parentesis colgantes al final
    raw = re.sub(r'[\[\(][^\]\)]*$', '', raw)
    raw = re.sub(r'[\s\-_.,–—\)]+$', '', raw).strip()
    return sanitize(raw), s_num

def is_directory(item):
    return item.get('filetype') == 'directory'

def is_promo(item):
    return bool(PROMO_KEYWORDS.search(strip_tags(item.get('label', '') or '')))

def get_episode_number(ep, fallback_idx):
    n = ep.get('episode', -1)
    if isinstance(n, int) and n > 0:
        return n
    lbl = ep.get('label', '') or ''
    for pat in EPISODE_PATTERNS:
        m = re.search(pat, lbl, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    # Intentar extraer numero del path del archivo
    filepath = ep.get('file', '') or ''
    for pat in EPISODE_PATTERNS:
        m = re.search(pat, filepath, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    return fallback_idx + 1


# ── JSON-RPC ──────────────────────────────────────────────────────────────────

def get_items(path):
    req = json.dumps({
        "jsonrpc": "2.0", "method": "Files.GetDirectory",
        "params": {"directory": path, "media": "video",
                   "properties": ["season", "episode", "title", "file"]},
        "id": 1
    })
    try:
        return json.loads(xbmc.executeJSONRPC(req)).get('result', {}).get('files', [])
    except Exception as e:
        log(f"get_items error: {e}")
        return []


# ── Metadatos ─────────────────────────────────────────────────────────────────

def load_metadata():
    if xbmcvfs.exists(METADATA_FILE):
        try:
            with xbmcvfs.File(METADATA_FILE, 'r') as f:
                data = f.read()
            meta = json.loads(data)
            log(f"Metadata cargado: {len(meta.get('tvshows',{}))} series, {len(meta.get('movies',{}))} pelis")
            return meta
        except Exception as e:
            log(f"Error cargando metadata: {e}")
    else:
        log(f"Metadata no existe aun: {METADATA_FILE}")
    return {"tvshows": {}, "movies": {}}

# ── Guardado a prueba de escrituras simultaneas ───────────────────────────────
# PROBLEMA (verificado en real, 12-nov-2026): el servicio y el menu guardan
# metadata.json ENTERO. Si coinciden en el tiempo, el segundo pisa lo que el
# primero acaba de escribir y esa serie/pelicula desaparece del registro sin
# dejar rastro (se paso de 82 series a 80 sin ningun borrado en el log).
# SOLUCION: antes de escribir se bloquea el fichero, se RELEE lo que hay en
# disco y se FUSIONA con lo nuestro; se escribe en un temporal y se sustituye
# de golpe (os.replace), asi que nunca queda un JSON a medias. Un borrado
# voluntario se respeta porque la serie queda en removed_series.

def _norm_key(name):
    return re.sub(r'[^a-z0-9]+', ' ', str(name).lower()).strip()

def _meta_lock():
    import fcntl
    fd = open(METADATA_FILE + ".lock", "a+")
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd

def _read_meta_file():
    try:
        with open(METADATA_FILE, "r", encoding="utf-8") as f:
            return json.loads(f.read())
    except Exception:
        return None

def _merge_meta(disco, mio):
    """Fusiona la copia del disco con la nuestra sin perder entradas."""
    if not isinstance(disco, dict) or not isinstance(mio, dict):
        return mio
    disco_borrados = list(disco.get("removed_series") or [])
    mio_borrados = list(mio.get("removed_series") or [])
    disco_borrados_norm = {_norm_key(x) for x in disco_borrados}
    mio_borrados_norm = {_norm_key(x) for x in mio_borrados}
    # Borrados que he hecho yo en esta operacion (aun no estaban en el disco)
    nuevos_borrados = mio_borrados_norm - disco_borrados_norm
    # Borrados que ha hecho OTRO mientras yo tenia una copia vieja en memoria:
    # mi copia los trae de vuelta y no debe resucitarlos.
    borrados_por_otro = disco_borrados_norm - mio_borrados_norm

    out = {}
    for clave in ("tvshows", "movies"):
        merged = {}
        for nombre, valor in (disco.get(clave) or {}).items():
            if _norm_key(nombre) in nuevos_borrados:
                continue          # lo he borrado yo en esta misma operacion
            merged[nombre] = valor
        for nombre, valor in (mio.get(clave) or {}).items():
            if _norm_key(nombre) in borrados_por_otro:
                continue          # otro proceso lo borro: no resucitarlo
            if isinstance(valor, dict) and isinstance(merged.get(nombre), dict):
                sub = dict(merged[nombre])
                sub.update(valor)
                merged[nombre] = sub
            else:
                merged[nombre] = valor
        out[clave] = merged
    out["removed_series"] = list(dict.fromkeys(disco_borrados + mio_borrados))
    for k, v in disco.items():
        if k not in out:
            out[k] = v
    for k, v in mio.items():
        if k not in out:
            out[k] = v
    return out

def save_metadata(meta):
    lock = None
    try:
        if not xbmcvfs.exists(ADDON_DATA):
            log("Creando directorio: %s" % ADDON_DATA)
            xbmcvfs.mkdirs(ADDON_DATA)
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
        log("Metadata guardado (%d bytes, fusion+bloqueo): %s" % (len(content), METADATA_FILE))
    except Exception as e:
        log("ERROR guardando metadata: %s" % e)
    finally:
        if lock:
            lock.close()

# ── Enlace DURADERO para Amazon (rama Watchlist a partir del GTI) ─────────────
# Al anadir una serie desde el BUSCADOR del add-on de Amazon, el enlace del
# resultado es .../pv/browse/search/<estanteria>/<serie>/<temporada>, y la rama
# "search" solo existe mientras dura la cache del catalogo del plugin: al
# caducar, el enlace guardado deja de valer y la serie se queda muerta.
# Lo unico estable es el GTI, asi que se guarda la rama Watchlist, que el plugin
# reconstruye siempre desde el GTI:
#   plugin://plugin.video.amazon-test/pv/browse/root/Watchlist/watchlist/tv/<serie>/<temporada>
# El mediatype/parent de cada GTI sale de la cache del plugin (videoCache.db,
# tabla videodata; si no esta, los antiguos PVVideoData*.pvdp).
_AMAZON_VD_DIR = xbmcvfs.translatePath(
    "special://profile/addon_data/plugin.video.amazon-test/")
_pv_videodata = None


def _amazon_videodata():
    global _pv_videodata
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
            except Exception as e:                          # noqa: BLE001
                log("videoCache.db ilegible (%s): %s"
                    % (os.path.basename(db), e))
    except Exception as e:                                  # noqa: BLE001
        log("No se pudo leer videoCache.db: %s" % e)
    if not _pv_videodata:
        try:
            import glob as _glob
            for path in sorted(_glob.glob(os.path.join(_AMAZON_VD_DIR, 'PVVideoData*')),
                               key=os.path.getmtime, reverse=True):
                try:
                    with open(path, 'r', encoding='utf-8') as f:
                        _pv_videodata = json.load(f)
                    break
                except Exception:                           # noqa: BLE001
                    pass
        except Exception:                                   # noqa: BLE001
            pass
    return _pv_videodata


def amazon_watchlist_url(series_gti, season_gti):
    return ("plugin://plugin.video.amazon-test/pv/browse/root/Watchlist/watchlist/tv/"
            "%s/%s" % (series_gti, season_gti))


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
        return url          # enlace de reproduccion: no depende del catalogo
    gtis = re.findall(r'amzn1\.dv\.gti\.[0-9a-fA-F-]+', url)
    if not gtis:
        return url
    vd = _amazon_videodata()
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
        return ("plugin://plugin.video.amazon-test/?asin=%s&mode=PlayVideo&name=%s"
                "&adult=0&trailer=0&selbitrate=0"
                % (movie[0], quote_plus(movie[1])))
    log("No se pudo normalizar el enlace de Amazon: %s" % url[:70])
    return url


def register_tvshow(show, s_num, path):
    path = normalize_amazon_url(path)
    log(f"Registrando serie: {show} T{s_num} → {path}")
    meta = load_metadata()
    meta.setdefault("tvshows", {}).setdefault(show, {})[str(s_num)] = path
    save_metadata(meta)

def register_movie(title, path):
    log(f"Registrando pelicula: {title} → {path}")
    meta = load_metadata()
    meta.setdefault("movies", {})[title] = path
    save_metadata(meta)


# ── Escritura de .strm ────────────────────────────────────────────────────────

def _xml_escape(text):
    return (text.replace('&', '&amp;').replace('<', '&lt;')
                .replace('>', '&gt;').replace('"', '&quot;'))


def _episode_title(ep, e_num):
    """Titulo limpio del episodio: '3. Adar' -> 'Adar'."""
    raw = (ep.get('label') or '').strip()
    raw = re.sub(r'^\s*\d+\s*[\.\)\-:]\s*', '', raw)
    return raw or (f"Capitulo {e_num}")


def write_episode_nfo(show_dir, show, s_num, e_num, title):
    """Escribe el .nfo del episodio si falta o cambio el titulo.

    Por que: con el .nfo junto al .strm, Kodi da el episodio por bueno y no
    consulta el buscador de internet; si el buscador no conoce la serie o el
    capitulo, sin .nfo lo DESCARTA ("No information found ... it won't be
    added to the library"). Es el mismo arreglo que ya hace el servicio.
    """
    nfo = os.path.join(show_dir, f"{show} S{s_num:02d}E{e_num:02d}.nfo")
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
    except Exception as exc:                    # noqa: BLE001
        log(f"  Error escribiendo nfo {nfo}: {exc}")
        return False


def write_episodes(show_dir, show, s_num, episodes, dp, offset, total):
    created = 0
    touched = 0
    if not episodes:
        # Sin episodios NO se crea la carpeta: una carpeta vacia deja la serie
        # a medias en Kodi ("No information found") y aqui no habia nada que ver.
        log(f"  T{s_num}: sin episodios, no se escribe nada")
        return 0
    if not xbmcvfs.exists(show_dir):
        try:
            xbmcvfs.mkdirs(show_dir)
        except Exception as exc:                # noqa: BLE001
            log(f"  Error creando la carpeta {show_dir}: {exc}")
            return 0
    for i, ep in enumerate(episodes):
        if dp.iscanceled():
            break
        ep_url = ep.get('file', '') or ''
        if not ep_url:
            continue
        e_num    = get_episode_number(ep, i)
        filename = f"{show} S{s_num:02d}E{e_num:02d}.strm"
        filepath = os.path.join(show_dir, filename)
        if not xbmcvfs.exists(filepath):
            log(f"Nuevo: {filename}")
            with xbmcvfs.File(filepath, 'w') as f:
                f.write(ep_url)
            created += 1
        else:
            # Actualizar si la URL cambio (FIX: refrescar .strm)
            try:
                with xbmcvfs.File(filepath, 'r') as f_read:
                    old_url = f_read.read()
                if old_url.rstrip('\r\n') != ep_url.rstrip('\r\n'):
                    log(f"Actualizado: {filename}")
                    with xbmcvfs.File(filepath, 'w') as f:
                        f.write(ep_url)
                    created += 1
            except Exception:
                pass
        if write_episode_nfo(show_dir, show, s_num, e_num, _episode_title(ep, e_num)):
            touched += 1
        dp.update(int((offset + i + 1) / max(total, 1) * 100),
                  f"T{s_num} · Episodio {e_num}")
    # Tocar la carpeta: Kodi 21 se salta los directorios "sin cambios"
    # (VideoInfoScanner: Skipping dir ... due to no change) y no llega a ver
    # los .strm nuevos.
    if created or touched:
        try:
            os.utime(show_dir, None)
        except Exception:                       # noqa: BLE001
            pass
    return created


# ── Añadir la serie a la biblioteca de Kodi (y comprobar que entra) ───────────

def _show_in_library(show_dir):
    """True si Kodi ya tiene una serie con ficheros dentro de `show_dir`."""
    req = json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.GetTVShows",
                      "params": {"properties": ["file"]}, "id": 1})
    try:
        res = json.loads(xbmc.executeJSONRPC(req))
    except Exception as exc:                    # noqa: BLE001
        log(f"  No se pudo consultar la biblioteca: {exc}")
        return False
    if not isinstance(res, dict):
        return False
    shows = (res.get("result") or {}).get("tvshows") or []
    prefix = show_dir.rstrip('/') + '/'
    for it in shows:
        if isinstance(it, dict) and (it.get('file') or '').startswith(prefix):
            return True
    return False


def _wait_in_library(show_dir, seconds=25):
    """Espera a que el escaneo (asincrono) meta la serie en la biblioteca."""
    waited = 0
    while waited < seconds:
        if _show_in_library(show_dir):
            return True
        xbmc.sleep(1500)
        waited += 1.5
    return _show_in_library(show_dir)


def write_tvshow_nfo(show_dir, show, year=''):
    """Deja un tvshow.nfo minimo para que Kodi añada la serie SIEMPRE.

    Solo se usa cuando el escaneo normal no la ha metido: sin tvshow.nfo Kodi
    tiene que reconocer el nombre con el buscador de internet y, si no lo
    reconoce (serie nueva, nombre raro), la descarta y no la añade nunca.
    Con tvshow.nfo la añade usando la informacion local.
    """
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
        log(f"Escrito tvshow.nfo (el buscador no la reconocia): {nfo}")
        return True
    except Exception as exc:                    # noqa: BLE001
        log(f"  Error escribiendo tvshow.nfo: {exc}")
        return False


def ensure_in_library(show_dir, show, year=''):
    """Escanea la carpeta de la serie y no para hasta que Kodi la tenga.

    1) Escanea ESA carpeta (no la raiz: escanear la raiz fue justo lo que
       dejaba la serie fuera) y espera a que aparezca en la biblioteca.
    2) Si no entra, escribe tvshow.nfo y vuelve a escanear.
    Devuelve True si al final esta en la biblioteca.
    """
    if not os.path.isdir(show_dir) and not xbmcvfs.exists(show_dir):
        return False
    # Aviso de fondo (no bloquea): si el buscador falla, la espera puede durar
    # medio minuto y sin esto parecia que Kodi se habia quedado colgado.
    bg = None
    try:
        bg = xbmcgui.DialogProgressBG()
        bg.create("Smart Library", f"Añadiendo '{show}' a la biblioteca...")
    except Exception:                           # noqa: BLE001
        bg = None
    try:
        log(f"Escaneando la carpeta de la serie: {show_dir}")
        scan_library(show_dir)
        if _wait_in_library(show_dir, 12):
            log("  La serie esta en la biblioteca")
            return True
        log("  Kodi no la ha añadido; se deja tvshow.nfo y se reescanea")
        if bg:
            bg.update(message=f"'{show}': añadiendo datos locales...")
        if write_tvshow_nfo(show_dir, show, year):
            scan_library(show_dir)
            return _wait_in_library(show_dir, 20)
        scan_library(show_dir)
        return _wait_in_library(show_dir, 12)
    finally:
        if bg:
            try:
                bg.close()
            except Exception:                   # noqa: BLE001
                pass



def _season_written(show_dir, show, s_num):
    """True si esa temporada ya tiene algun .strm en la carpeta."""
    try:
        prefix = f"{show} S{s_num:02d}E"
        return any(n.startswith(prefix) and n.endswith('.strm')
                   for n in os.listdir(show_dir))
    except Exception:                           # noqa: BLE001
        return False


# ── Diálogos ──────────────────────────────────────────────────────────────────

def ask(prompt, default, numeric=False):
    result = xbmcgui.Dialog().input(
        prompt, defaultt=str(default or ''),
        type=xbmcgui.INPUT_NUMERIC if numeric else xbmcgui.INPUT_ALPHANUM)
    if result is None or result == '':
        return None
    if numeric:
        try:
            return int(result)
        except ValueError:
            return default
    return sanitize(result.strip()) or None


# ── Modo película ─────────────────────────────────────────────────────────────

def write_movie_nfo(movie_dir, title):
    """Deja el .nfo de la película UNA sola vez, al añadirla.

    Sin .nfo, si el buscador de internet no reconoce el título, Kodi descarta
    el .strm y la película no entra en la biblioteca. Se escribe aquí y no en
    el servicio: una película no se "sigue", se añade y a correr.
    """
    m = re.search(r'\((\d{4})\)', title or '')
    year = m.group(1) if m else ''
    name = re.sub(r'\s*\(\d{4}\)\s*$', '', title or '').strip() or title
    lines = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
             '<movie>',
             '  <title>%s</title>' % _xml_escape(name)]
    if year:
        lines.append('  <year>%s</year>' % year)
    lines.append('</movie>')
    nfo = os.path.join(movie_dir, "%s.nfo" % title)
    try:
        with xbmcvfs.File(nfo, 'w') as f:
            f.write("\n".join(lines) + "\n")
        return True
    except Exception as exc:                    # noqa: BLE001
        log("  error escribiendo nfo de pelicula %s: %s" % (nfo, exc))
        return False


def handle_movie(label, path):
    clean     = strip_tags(label)
    year_m    = re.search(r'\((\d{4})\)', clean)
    year      = year_m.group(1) if year_m else ''
    title_raw = re.sub(r'\(\d{4}\)', '', clean).strip()
    title_raw = sanitize(re.sub(r'[\s\-_.,–—]+$', '', title_raw))

    title = ask("Título de la película", title_raw)
    if not title:
        return

    if not year:
        year = ask("Año (dejar vacío si no se conoce)", '') or ''

    movie_name = f"{title} ({year})" if year else title
    movie_dir  = os.path.join(MOVIES_DIR, movie_name)
    if not xbmcvfs.exists(movie_dir):
        xbmcvfs.mkdirs(movie_dir)

    strm_path = os.path.join(movie_dir, f"{movie_name}.strm")
    if xbmcvfs.exists(strm_path):
        xbmcgui.Dialog().notification("Smart Library",
            f"'{movie_name}' ya estaba en la librería",
            xbmcgui.NOTIFICATION_INFO, 3000)
        return

    path = normalize_amazon_url(path)

    with xbmcvfs.File(strm_path, 'w') as f:
        f.write(path)

    write_movie_nfo(movie_dir, movie_name)

    register_movie(movie_name, path)
    log(f"Película añadida: {movie_name}")
    xbmcgui.Dialog().notification("Smart Library",
        f"Película añadida: {movie_name} ✓",
        xbmcgui.NOTIFICATION_INFO, 4000)
    scan_library(MOVIES_DIR)
    notify_service()


# ── Actualización manual ──────────────────────────────────────────────────────


def _get_items_safe(path, timeout=15):
    """Obtiene items con timeout y filtra solo dicts."""
    result = []
    def worker():
        for media in ("video", "files"):
            try:
                req = json.dumps({
                    "jsonrpc": "2.0", "method": "Files.GetDirectory",
                    "params": {"directory": path, "media": media,
                               "properties": ["season", "episode", "title", "file"]},
                    "id": 1
                })
                res = json.loads(xbmc.executeJSONRPC(req))
                if res.get('error'):
                    continue
                items = res.get('result', {}).get('files', [])
                if isinstance(items, list) and items:
                    result.extend(it for it in items if isinstance(it, dict))
                    return
            except:
                pass
    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout)
    return result


def _fix_amazon_path(path):
    """Intenta reparar rutas Amazon quitando el GUID de temporada (ultimo segmento)."""
    if 'amazon' not in path.lower():
        return path
    parts = path.rstrip('/').rsplit('/', 1)
    if len(parts) < 2:
        return path
    # Solo reparar si el ultimo segmento contiene un GUID (amzn1.dv.gti.xxx)
    last = parts[1]
    if 'amzn1.dv.gti.' in last:
        fixed = parts[0] + '/'
        log("  Ruta reparada (quitado GUID temporada): %s" % fixed[:80])
        return fixed
    return path


def _do_check():
    """Ejecuta la comprobacion en el hilo actual (sin UI)."""
    meta = load_metadata()
    new_count = 0
    removed = meta.get("removed_series", [])
    active = {s: seas for s, seas in meta.get("tvshows", {}).items() if s not in removed}
    path_fixes = []
    
    for show, seasons in active.items():
        show_dir = os.path.join(TVSHOWS_DIR, show)
        # Sin carpeta todavia: se crea al escribir el primer episodio (write
        # dentro del bucle). Antes se creaba aqui y las series sin episodios
        # dejaban una carpeta vacia que Kodi no añadia.
        log("Revisando: %s" % show)
        
        for s_str, season_path in list(seasons.items()):
            if not season_path:
                continue
            try:
                s_num = int(s_str)
            except:
                continue
            
            log("  T%d: %s" % (s_num, season_path[:60]))
            
            episodes = _get_items_safe(season_path)
            if not episodes and 'amazon' in season_path.lower():
                fixed_path = _fix_amazon_path(season_path)
                if fixed_path != season_path:
                    log("  Reintentando ruta reparada para %s T%d" % (show, s_num))
                    eps2 = _get_items_safe(fixed_path)
                    if eps2:
                        log("  Ruta reparada FUNCIONA para %s T%d" % (show, s_num))
                        episodes = eps2
                        path_fixes.append((show, s_str, fixed_path))
            
            if not episodes:
                log("  T%d: SIN EPISODIOS" % s_num)
                continue
            
            for i, ep in enumerate(episodes):
                ep_url = ep.get('file', '') or ''
                if not ep_url:
                    continue
                e_num = get_episode_number(ep, i)
                fname = "%s S%02dE%02d.strm" % (show, s_num, e_num)
                fpath = os.path.join(show_dir, fname)
                if not xbmcvfs.exists(fpath):
                    log("  -> Nuevo: %s" % fname)
                    try:
                        if not xbmcvfs.exists(show_dir):
                            xbmcvfs.mkdirs(show_dir)
                        with xbmcvfs.File(fpath, 'w') as f:
                            f.write(ep_url)
                        write_episode_nfo(show_dir, show, s_num, e_num,
                                          _episode_title(ep, e_num))
                        new_count += 1
                    except:
                        pass

    if new_count:
        for show in active:
            try:
                os.utime(os.path.join(TVSHOWS_DIR, show), None)
            except Exception:
                pass
    
    # Guardar reparaciones de rutas
    if path_fixes:
        for show, s_str, fixed_path in path_fixes:
            meta["tvshows"][show][s_str] = fixed_path
        save_metadata(meta)
        log("%d ruta(s) Amazon reparadas" % len(path_fixes))
    
    return new_count


def _force_check():
    """Lanza la comprobacion en segundo plano sin bloquear la UI."""
    xbmcgui.Dialog().notification(
        "Smart Library",
        "Comprobando series en segundo plano...",
        xbmcgui.NOTIFICATION_INFO, 2000)
    
    def worker():
        try:
            new_count = _do_check()
            if new_count:
                msg = "%d episodio(s) nuevo(s) encontrados" % new_count
                xbmcgui.Dialog().notification("Smart Library", msg,
                    xbmcgui.NOTIFICATION_INFO, 4000)
            else:
                xbmcgui.Dialog().notification("Smart Library",
                    "Sin episodios nuevos",
                    xbmcgui.NOTIFICATION_INFO, 3000)
            
            # Escanear para que Kodi los vea
            req = json.dumps({
                "jsonrpc": "2.0", "method": "VideoLibrary.Scan",
                "params": {"directory": TVSHOWS_DIR, "showdialogs": False},
                "id": 1
            })
            xbmc.executeJSONRPC(req)
        except Exception as e:
            log("Error en _force_check: %s" % e)
    
    t = threading.Thread(target=worker, daemon=True)
    t.start()

def manual_update():
    """Lanza una comprobación de episodios nuevos de forma inmediata."""
    _force_check()


# ── Eliminar de la librería ───────────────────────────────────────────────────

# Para ordenar alfabéticamente sin acentos ni mayúsculas
_ACCENTS = str.maketrans("áàäâãÁÀÄÂÃéèëêÉÈËÊíìïîÍÌÏÎóòöôõÓÒÖÔÕúùüûÚÙÜÛñÑçÇ",
                         "aaaaaAAAAAeeeeEEEEiiiiIIIIoooooOOOOOuuuuUUUUnNcC")


def _sort_key(text):
    """Clave de orden alfabético: sin acentos y sin distinguir mayúsculas."""
    return (text or "").translate(_ACCENTS).casefold()


def _delete_tree(folder):
    """Borra recursivamente una carpeta y todo su contenido.

    Usa os/shutil (fiable en rutas locales); si no aplica, cae a xbmcvfs.
    Devuelve True si la carpeta ya no existe.
    """
    if os.path.isdir(folder):
        try:
            shutil.rmtree(folder, ignore_errors=True)
        except Exception as exc:                # noqa: BLE001
            log(f"borrar carpeta: error: {folder}: {exc}")
        if not os.path.exists(folder):
            return True
    try:
        dirs, files = xbmcvfs.listdir(folder)
    except Exception:                           # noqa: BLE001
        dirs, files = [], []
    for f in files:
        try:
            xbmcvfs.delete(os.path.join(folder, f))
        except Exception:                       # noqa: BLE001
            pass
    for d in dirs:
        _delete_tree(os.path.join(folder, d))
    try:
        xbmcvfs.rmdir(folder)
    except Exception:                           # noqa: BLE001
        pass
    return not os.path.exists(folder)


def _remove_from_kodi_library(kind, name, folder):
    """Quita de la BIBLIOTECA DE KODI las entradas cuyo fichero esté dentro de *folder*.

    Sin esto, aunque se borren los .strm, la serie/película sigue apareciendo en
    Kodi (la entrada de la BD no se limpia hasta un 'Limpiar biblioteca' manual).
    """
    if kind == "tvshow":
        method, idkey, remove = "VideoLibrary.GetTVShows", "tvshowid", "VideoLibrary.RemoveTVShow"
    else:
        method, idkey, remove = "VideoLibrary.GetMovies", "movieid", "VideoLibrary.RemoveMovie"
    req = json.dumps({"jsonrpc": "2.0", "method": method,
                      "params": {"properties": ["file"]}, "id": 1})
    try:
        resp = json.loads(xbmc.executeJSONRPC(req))
        items = (resp.get("result", {}) or {}).get(
            "tvshows" if kind == "tvshow" else "movies", []) or []
    except Exception as exc:                    # noqa: BLE001
        log(f"limpiar biblioteca: fallo listando {kind}: {exc}")
        return
    prefix = folder.rstrip("/") + "/"
    n = 0
    for it in items:
        f = it.get("file") or ""
        if f.startswith(prefix) or f.rstrip("/") == folder.rstrip("/"):
            try:
                xbmc.executeJSONRPC(json.dumps(
                    {"jsonrpc": "2.0", "method": remove,
                     "params": {idkey: it.get(idkey)}, "id": 1}))
                n += 1
            except Exception as exc:            # noqa: BLE001
                log(f"limpiar biblioteca: fallo quitando {f}: {exc}")
    log(f"limpiar biblioteca: {n} entrada(s) quitadas de {kind} '{name}'")


def remove_from_library(label):
    """
    Elimina una serie o película del registro, borra su carpeta y la saca de la
    BIBLIOTECA DE KODI. Esta es la única forma de que el servicio deje de rastrearla.
    """
    meta = load_metadata()

    # Construir lista ORDENADA alfabéticamente (series primero, luego películas)
    options = []
    keys    = []
    for show in sorted(meta.get("tvshows", {}), key=_sort_key):
        options.append(f"📺  {show}")
        keys.append(("tvshow", show))
    for movie in sorted(meta.get("movies", {}), key=_sort_key):
        options.append(f"🎬  {movie}")
        keys.append(("movie", movie))

    if not options:
        xbmcgui.Dialog().ok("Smart Library", "No hay nada registrado en la librería.")
        return

    idx = xbmcgui.Dialog().select("¿Qué quieres eliminar?", options)
    if idx < 0:
        return

    kind, name = keys[idx]

    if not xbmcgui.Dialog().yesno("Smart Library",
            f"¿Eliminar '{name}' de la librería?\n"
            "Se borrarán los ficheros y la entrada de la biblioteca de Kodi."):
        return

    if kind == "tvshow":
        folder = os.path.join(TVSHOWS_DIR, name)
        del meta["tvshows"][name]
    else:
        folder = os.path.join(MOVIES_DIR, name)
        del meta["movies"][name]

    # 1) Sacar de la biblioteca de Kodi (ANTES de borrar los ficheros)
    _remove_from_kodi_library(kind, name, folder)

    # 2) Borrar la carpeta y TODO su contenido (los .strm y lo que haya dentro).
    #    OJO: xbmcvfs.exists() devuelve False para carpetas sin barra final en este
    #    Kodi -> comprobamos tambien (y sobre todo) con os.path.isdir.
    log(f"Borrado '{name}': carpeta={folder} isdir={os.path.isdir(folder)}")
    if os.path.isdir(folder) or xbmcvfs.exists(folder):
        ok = _delete_tree(folder)
        log(f"Carpeta eliminada: {folder} (ok={ok})")
    else:
        log(f"Aviso: la carpeta ya no existe: {folder}")

    # 3) Marcarla como eliminada para que el servicio no la vuelva a crear
    removed = meta.get("removed_series", []) or []
    if name not in removed:
        removed.append(name)
    meta["removed_series"] = removed

    save_metadata(meta)
    xbmcgui.Dialog().notification("Smart Library",
        f"'{name}' eliminado de la librería", xbmcgui.NOTIFICATION_INFO, 3000)
    scan_library(TVSHOWS_DIR if kind == "tvshow" else MOVIES_DIR)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    item  = sys.listitem
    label = item.getLabel()
    path  = item.getPath()
    log(f"label='{label}'  path='{path}'")

    # Rechazar paths que no son de plugin SOLO si no es actualización
    is_local_path = path.startswith('videodb://') or path.startswith('/') or not path

    # Forzar mostrar el dialogo incluso desde paths locales
    if is_local_path:
        # Solo mostrar opciones de gestión (no añadir)
        choice = xbmcgui.Dialog().select(
            "Smart Library",
            ["🔄  Actualizar series ahora", "🗑️  Eliminar de la librería"])
        if choice < 0:
            return
        if choice == 0:
            manual_update()
            return
        if choice == 1:
            remove_from_library(label)
            return

    choice = xbmcgui.Dialog().select(
        "Smart Library",
        ["📺  Añadir Serie o Temporada", "🎬  Añadir Película",
         "🗑️  Eliminar de la librería",  "🔄  Actualizar series ahora"])
    if choice < 0:
        return

    if choice == 1:
        handle_movie(label, path)
        return
    if choice == 2:
        remove_from_library(label)
        return
    if choice == 3:
        manual_update()
        return

    # ── Serie / Temporada ─────────────────────────────────────────────────────
    show, s_num_hint = extract_show_and_season(label)
    show = ask("Nombre de la serie", show)
    if not show:
        return

    items = get_items(path)
    if not items:
        xbmcgui.Dialog().ok("Smart Library",
            f"No se encontró contenido.\nSerie: {show}")
        return

    has_dirs = any(is_directory(it) for it in items)
    show_dir = os.path.join(TVSHOWS_DIR, show)
    # OJO: la carpeta NO se crea aqui. Se crea al escribir el primer episodio
    # (create_folder_if_needed dentro de write_episodes). Si se creaba antes y
    # al final no se escribia nada, quedaba una carpeta vacia y Kodi la daba
    # por buena sin añadir la serie ("No information found").

    dp = xbmcgui.DialogProgress()
    total_created = 0
    last_s_num = None

    # ── Serie completa ────────────────────────────────────────────────────────
    if has_dirs:
        seasons = [it for it in items if is_directory(it)]
        dp.create("Smart Library", f"{show} — Serie completa")
        season_data = []
        for s in seasons:
            spath = normalize_amazon_url(s.get('file', ''))
            eps   = [e for e in get_items(spath) if not is_promo(e)]
            s_num, _ = find_season(strip_tags(s.get('label', '')))
            if s_num is None:
                s_num, _ = find_season(spath)
            s_num = s_num or (len(season_data) + 1)
            season_data.append((s_num, eps, spath))

        total_eps = sum(len(e) for _, e, _p in season_data)
        offset = 0
        for s_num, eps, spath in season_data:
            if dp.iscanceled():
                break
            created = write_episodes(show_dir, show, s_num, eps, dp, offset, total_eps)
            total_created += created
            offset += len(eps)
            # Solo se registra la temporada si de verdad tiene episodios: si no,
            # el servicio la reintentaria cada 6 h y volveria a dejar la carpeta
            # vacia.
            if created or _season_written(show_dir, show, s_num):
                register_tvshow(show, s_num, spath)
                last_s_num = s_num
            else:
                log(f"  T{s_num}: sin episodios, no se registra")

    # ── Temporada individual ──────────────────────────────────────────────────
    else:
        # Default 1: las series que no traen carpetas de temporada son la
        # temporada 1. Antes el dialogo salia vacio y, al dejarlo en blanco o
        # cancelar, la serie quedaba fuera de la biblioteca.
        s_num = ask("Número de temporada", s_num_hint or 1, numeric=True)
        if s_num is None:
            s_num = s_num_hint or 1
        episodes = [it for it in items if not is_directory(it) and not is_promo(it)]
        dp.create("Smart Library", f"{show} — Temporada {s_num}")
        total_created = write_episodes(show_dir, show, s_num, episodes, dp, 0, len(episodes))
        if total_created or _season_written(show_dir, show, s_num):
            register_tvshow(show, s_num, path)
            last_s_num = s_num
        else:
            log(f"  T{s_num}: sin episodios, no se registra")

    dp.close()

    # ── Meter la serie en la biblioteca y COMPROBAR que ha entrado ────────────
    in_lib = False
    if last_s_num is not None and (os.path.isdir(show_dir) or xbmcvfs.exists(show_dir)):
        in_lib = ensure_in_library(show_dir, show)

    if total_created > 0 and in_lib:
        msg  = f"{show}: {total_created} episodio(s) añadidos ✓"
        icon = xbmcgui.NOTIFICATION_INFO
    elif total_created > 0:
        msg  = f"{show}: {total_created} escritos, pero Kodi no la ha añadido (mira el log)"
        icon = xbmcgui.NOTIFICATION_WARNING
    elif in_lib:
        msg  = f"{show}: ya estaba en la biblioteca"
        icon = xbmcgui.NOTIFICATION_INFO
    else:
        msg  = f"{show}: sin episodios nuevos"
        icon = xbmcgui.NOTIFICATION_INFO
    xbmcgui.Dialog().notification("Smart Library", msg, icon, 5000)
    notify_service()


if __name__ == '__main__':
    main()