# -*- coding: utf-8 -*-
"""Smart Library — menu contextual (anadir serie/pelicula, eliminar, actualizar).

v6.15.0
-------
Todo lo comun esta en slcommon.py. Esta version:
  * quita la copia vieja del actualizador que habia aqui (_do_check / _force_check
    / _fix_amazon_path): "Actualizar series ahora" llama al check_and_update() del
    servicio, con lo que ese boton hereda todos los arreglos (re-resolver por
    titulo, temporadas nuevas, enlaces duraderos de Amazon);
  * al volver a anadir una serie la quita de removed_series (antes quedaba
    bloqueada para siempre);
  * las peliculas ya no se apuntan en removed_series (esa lista es de series);
  * los listados tienen timeout: antes un add-on colgado bloqueaba el menu;
  * numeracion de episodios sin choques y titulos de episodio sin etiquetas
    [COLOR]/[B] dentro del .nfo.
"""

import json
import os
import re
import shutil
import sys
import threading

import xbmc
import xbmcgui
import xbmcvfs

try:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE and _HERE not in sys.path:
        sys.path.insert(0, _HERE)
except Exception:                                          # noqa: BLE001
    pass

import slcommon as sc                                        # noqa: E402
import service as svc                                        # noqa: E402

log = sc.log
log_aviso = sc.log_aviso

TVSHOWS_DIR = sc.TVSHOWS_DIR
MOVIES_DIR = sc.MOVIES_DIR


# ── Utilidades ────────────────────────────────────────────────────────────────

def notify_service():
    """Avisa al servicio de que hay datos nuevos para que compruebe ya."""
    xbmc.executebuiltin('NotifyAll(%s,%s.Updated,"")' % (sc.ADDON_ID, sc.ADDON_ID))


def scan_library(path=None):
    sc.scan_library(path)


def is_directory(item):
    return item.get('filetype') == 'directory'


def find_season(text):
    """(numero, posicion) del numero de temporada dentro del texto."""
    texto = sc.strip_tags(text)
    for pat in sc.SEASON_PATTERNS:
        m = re.search(pat, texto, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1)), m.start()
            except (IndexError, ValueError):
                continue
    return None, None


def extract_show_and_season(label):
    clean = sc.strip_tags(label)
    s_num, s_pos = find_season(clean)
    raw = clean[:s_pos] if s_pos is not None else clean
    while '[' in raw and ']' in raw:
        raw = re.sub(r'\[[^\[\]]*\]', '', raw)
    while '(' in raw and ')' in raw:
        raw = re.sub(r'\([^()]*\)', '', raw)
    raw = re.sub(r'[\[\(][^\]\)]*$', '', raw)
    raw = re.sub(r'[\s\-_.,–—\)]+$', '', raw).strip()
    return sc.sanitize(raw), s_num


def get_items(path, timeout=30):
    """Files.GetDirectory con timeout, sin bloquear la interfaz.

    Antes el menu llamaba a una version sin timeout: un add-on colgado dejaba
    Kodi congelado 30-60 s sin decir nada.
    """
    box = {}

    def worker():
        for media in ("video", "files"):
            try:
                req = json.dumps({
                    "jsonrpc": "2.0", "method": "Files.GetDirectory",
                    "params": {"directory": path, "media": media,
                               "properties": ["season", "episode", "title", "file"]},
                    "id": 1,
                })
                res = json.loads(xbmc.executeJSONRPC(req))
                if res.get('error'):
                    log_aviso("get_items %s: %s" % (media, json.dumps(res['error'])[:160]))
                    continue
                items = (res.get('result') or {}).get('files') or []
                if isinstance(items, list) and items:
                    box['items'] = [it for it in items if isinstance(it, dict)]
                    return
            except Exception as exc:                       # noqa: BLE001
                log_aviso("get_items %s: %s" % (media, exc))
        box['items'] = []

    t = threading.Thread(target=worker)
    t.daemon = True
    t.start()
    t.join(timeout)
    if t.is_alive():
        log_aviso("get_items: sin respuesta en %ss — %s" % (timeout, path[:70]))
        return []
    return box.get('items', [])


# ── Registro ──────────────────────────────────────────────────────────────────

def register_tvshow(show, s_num, path):
    path = sc.normalize_amazon_url(path)
    log("Registrando serie: %s T%s -> %s" % (show, s_num, path))
    meta = sc.load_metadata()
    meta.setdefault("tvshows", {}).setdefault(show, {})[str(s_num)] = path
    if sc.desmarcar_eliminada(meta, show):
        log("  %s: quitada de removed_series (se ha vuelto a anadir)" % show)
    sc.save_metadata(meta)


def register_movie(title, path):
    log("Registrando pelicula: %s -> %s" % (title, path))
    meta = sc.load_metadata()
    meta.setdefault("movies", {})[title] = path
    sc.save_metadata(meta)


# ── Escritura de .strm ────────────────────────────────────────────────────────

def write_episodes(show_dir, show, s_num, episodes, dp, offset, total):
    """Crea/refresca los .strm de una temporada (con barra de progreso)."""
    created = touched = 0
    if not episodes:
        log("  T%s: sin episodios, no se escribe nada" % s_num)
        return 0
    if not sc.ensure_dir(show_dir):
        return 0
    for i, (ep, e_num) in enumerate(sc.numerar_episodios(episodes)):
        if dp.iscanceled():
            break
        ep_url = ep.get('file', '') or ''
        if not ep_url:
            continue
        filename = "%s S%02dE%02d.strm" % (show, s_num, e_num)
        filepath = os.path.join(show_dir, filename)
        if not xbmcvfs.exists(filepath):
            log("Nuevo: %s" % filename)
            with xbmcvfs.File(filepath, 'w') as f:
                f.write(ep_url)
            created += 1
        else:
            try:
                with xbmcvfs.File(filepath, 'r') as f_read:
                    old_url = f_read.read()
                if old_url.rstrip('\r\n') != ep_url.rstrip('\r\n'):
                    log("Actualizado: %s" % filename)
                    with xbmcvfs.File(filepath, 'w') as f:
                        f.write(ep_url)
                    created += 1
            except Exception as exc:                       # noqa: BLE001
                log_aviso("no se pudo leer %s: %s" % (filename, exc))
        if sc.write_episode_nfo(show_dir, show, s_num, e_num,
                                sc.episode_title(ep, e_num)):
            touched += 1
        dp.update(int((offset + i + 1) / max(total, 1) * 100),
                  "T%s · Episodio %d" % (s_num, e_num))
    # Tocar la carpeta: Kodi 21 se salta los directorios "sin cambios".
    if created or touched:
        try:
            os.utime(show_dir, None)
        except Exception:                                  # noqa: BLE001
            pass
    return created


def _season_written(show_dir, show, s_num):
    """True si esa temporada ya tiene algun .strm en la carpeta."""
    try:
        prefix = "%s S%02dE" % (show, s_num)
        return any(n.startswith(prefix) and n.endswith('.strm')
                   for n in os.listdir(show_dir))
    except Exception:                                      # noqa: BLE001
        return False


# ── Meter la serie en la biblioteca y comprobar que ha entrado ────────────────

def _show_in_library(show_dir):
    """True si Kodi ya tiene una serie con ficheros dentro de `show_dir`."""
    req = json.dumps({"jsonrpc": "2.0", "method": "VideoLibrary.GetTVShows",
                      "params": {"properties": ["file"]}, "id": 1})
    try:
        res = json.loads(xbmc.executeJSONRPC(req))
    except Exception as exc:                               # noqa: BLE001
        log_aviso("  No se pudo consultar la biblioteca: %s" % exc)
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
    waited = 0
    while waited < seconds:
        if _show_in_library(show_dir):
            return True
        xbmc.sleep(1500)
        waited += 1.5
    return _show_in_library(show_dir)


def ensure_in_library(show_dir, show, year=''):
    """Escanea la carpeta de la serie y no para hasta que Kodi la tenga."""
    if not sc.dir_exists(show_dir):
        return False
    bg = None
    try:
        bg = xbmcgui.DialogProgressBG()
        bg.create("Smart Library", "Anadiendo '%s' a la biblioteca..." % show)
    except Exception:                                      # noqa: BLE001
        bg = None
    try:
        log("Escaneando la carpeta de la serie: %s" % show_dir)
        scan_library(show_dir)
        if _wait_in_library(show_dir, 12):
            log("  La serie esta en la biblioteca")
            return True
        log("  Kodi no la ha anadido; se deja tvshow.nfo y se reescanea")
        if bg:
            bg.update(message="'%s': anadiendo datos locales..." % show)
        if sc.write_tvshow_nfo(show_dir, show, year):
            scan_library(show_dir)
            return _wait_in_library(show_dir, 20)
        scan_library(show_dir)
        return _wait_in_library(show_dir, 12)
    finally:
        if bg:
            try:
                bg.close()
            except Exception:                              # noqa: BLE001
                pass


# ── Dialogos ──────────────────────────────────────────────────────────────────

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
    return sc.sanitize(result.strip()) or None


# ── Pelicula ──────────────────────────────────────────────────────────────────

def handle_movie(label, path):
    clean = sc.strip_tags(label)
    year_m = re.search(r'\((\d{4})\)', clean)
    year = year_m.group(1) if year_m else ''
    title_raw = re.sub(r'\(\d{4}\)', '', clean).strip()
    title_raw = sc.sanitize(re.sub(r'[\s\-_.,–—]+$', '', title_raw))

    title = ask("Titulo de la pelicula", title_raw)
    if not title:
        return

    if not year:
        year = ask("Ano (dejar vacio si no se conoce)", '') or ''

    movie_name = "%s (%s)" % (title, year) if year else title
    movie_dir = os.path.join(MOVIES_DIR, movie_name)
    if not sc.ensure_dir(movie_dir):
        return

    strm_path = os.path.join(movie_dir, "%s.strm" % movie_name)
    if xbmcvfs.exists(strm_path):
        xbmcgui.Dialog().notification(
            "Smart Library", "'%s' ya estaba en la libreria" % movie_name,
            xbmcgui.NOTIFICATION_INFO, 3000)
        return

    path = sc.normalize_amazon_url(path)

    with xbmcvfs.File(strm_path, 'w') as f:
        f.write(path)

    sc.write_movie_nfo(movie_dir, movie_name)

    register_movie(movie_name, path)
    log("Pelicula anadida: %s" % movie_name)
    xbmcgui.Dialog().notification(
        "Smart Library", "Pelicula anadida: %s" % movie_name,
        xbmcgui.NOTIFICATION_INFO, 4000)
    scan_library(MOVIES_DIR)
    notify_service()


# ── Actualizacion manual (usa el actualizador del servicio) ────────────────────

def manual_update():
    """"Actualizar series ahora": lanza el MISMO check que el servicio.

    Antes esto llamaba a una copia vieja del actualizador (_do_check) que no
    re-resolvia por titulo, no veia temporadas nuevas ni normalizaba los
    enlaces de Amazon, y solo creaba .strm que faltaban.
    """
    xbmcgui.Dialog().notification(
        "Smart Library", "Comprobando series en segundo plano...",
        xbmcgui.NOTIFICATION_INFO, 2000)

    def worker():
        try:
            changed = svc.check_and_update()
            if changed > 0:
                log("Manual: %d cambio(s) — escaneando libreria" % changed)
                sc.scan_library()
                msg = "%d episodio(s) nuevo(s) o actualizado(s)" % changed
            else:
                msg = "Sin episodios nuevos"
            xbmcgui.Dialog().notification("Smart Library", msg,
                                          xbmcgui.NOTIFICATION_INFO, 4000)
        except Exception as exc:                           # noqa: BLE001
            log_aviso("Error en la actualizacion manual: %s" % exc)
            xbmcgui.Dialog().notification(
                "Smart Library", "Fallo al actualizar (mira el log)",
                xbmcgui.NOTIFICATION_WARNING, 4000)

    threading.Thread(target=worker, daemon=True).start()


# ── Eliminar de la libreria ───────────────────────────────────────────────────

_ACCENTS = str.maketrans("áàäâãÁÀÄÂÃéèëêÉÈËÊíìïîÍÌÏÎóòöôõÓÒÖÔÕúùüûÚÙÜÛñÑçÇ",
                         "aaaaaAAAAAeeeeEEEEiiiiIIIIoooooOOOOOuuuuUUUUnNcC")


def _sort_key(text):
    """Orden alfabetico sin acentos y sin distinguir mayusculas."""
    return (text or "").translate(_ACCENTS).casefold()


def _delete_tree(folder):
    """Borra recursivamente una carpeta y todo su contenido."""
    if os.path.isdir(folder):
        try:
            shutil.rmtree(folder, ignore_errors=True)
        except Exception as exc:                           # noqa: BLE001
            log_aviso("borrar carpeta: error: %s: %s" % (folder, exc))
        if not os.path.exists(folder):
            return True
    try:
        dirs, files = xbmcvfs.listdir(folder)
    except Exception:                                      # noqa: BLE001
        dirs, files = [], []
    for f in files:
        try:
            xbmcvfs.delete(os.path.join(folder, f))
        except Exception:                                  # noqa: BLE001
            pass
    for d in dirs:
        _delete_tree(os.path.join(folder, d))
    try:
        xbmcvfs.rmdir(folder)
    except Exception:                                      # noqa: BLE001
        pass
    return not os.path.exists(folder)


def _remove_from_kodi_library(kind, name, folder):
    """Quita de la biblioteca de Kodi las entradas cuyo fichero este en *folder*."""
    if kind == "tvshow":
        method, idkey, remove = ("VideoLibrary.GetTVShows", "tvshowid",
                                 "VideoLibrary.RemoveTVShow")
    else:
        method, idkey, remove = ("VideoLibrary.GetMovies", "movieid",
                                 "VideoLibrary.RemoveMovie")
    req = json.dumps({"jsonrpc": "2.0", "method": method,
                      "params": {"properties": ["file"]}, "id": 1})
    try:
        resp = json.loads(xbmc.executeJSONRPC(req))
        items = (resp.get("result", {}) or {}).get(
            "tvshows" if kind == "tvshow" else "movies", []) or []
    except Exception as exc:                               # noqa: BLE001
        log_aviso("limpiar biblioteca: fallo listando %s: %s" % (kind, exc))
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
            except Exception as exc:                       # noqa: BLE001
                log_aviso("limpiar biblioteca: fallo quitando %s: %s" % (f, exc))
    log("limpiar biblioteca: %d entrada(s) quitadas de %s '%s'" % (n, kind, name))


def remove_from_library(label):
    """Elimina una serie o pelicula del registro, del disco y de la biblioteca."""
    meta = sc.load_metadata()

    options, keys = [], []
    for show in sorted(meta.get("tvshows", {}), key=_sort_key):
        options.append("📺  %s" % show)
        keys.append(("tvshow", show))
    for movie in sorted(meta.get("movies", {}), key=_sort_key):
        options.append("🎬  %s" % movie)
        keys.append(("movie", movie))

    if not options:
        xbmcgui.Dialog().ok("Smart Library", "No hay nada registrado en la libreria.")
        return

    idx = xbmcgui.Dialog().select("¿Que quieres eliminar?", options)
    if idx < 0:
        return
    kind, name = keys[idx]

    if not xbmcgui.Dialog().yesno("Smart Library",
            "¿Eliminar '%s' de la libreria?\n"
            "Se borraran los ficheros y la entrada de la biblioteca de Kodi." % name):
        return

    if kind == "tvshow":
        folder = os.path.join(TVSHOWS_DIR, name)
        del meta["tvshows"][name]
    else:
        folder = os.path.join(MOVIES_DIR, name)
        del meta["movies"][name]

    # 1) Sacar de la biblioteca de Kodi (antes de borrar los ficheros)
    _remove_from_kodi_library(kind, name, folder)

    # 2) Borrar la carpeta y todo su contenido
    log("Borrado '%s': carpeta=%s isdir=%s" % (name, folder, os.path.isdir(folder)))
    if sc.dir_exists(folder):
        ok = _delete_tree(folder)
        log("Carpeta eliminada: %s (ok=%s)" % (folder, ok))
    else:
        log("Aviso: la carpeta ya no existe: %s" % folder)

    # 3) Marcarla como eliminada para que el servicio no la vuelva a crear.
    #    Solo las series: la lista es de series y las peliculas no se siguen.
    if kind == "tvshow":
        sc.marcar_eliminada(meta, name)

    sc.save_metadata(meta)
    xbmcgui.Dialog().notification(
        "Smart Library", "'%s' eliminado de la libreria" % name,
        xbmcgui.NOTIFICATION_INFO, 3000)
    scan_library(TVSHOWS_DIR if kind == "tvshow" else MOVIES_DIR)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    item = sys.listitem
    label = item.getLabel()
    path = item.getPath()
    log("label=%r path=%r" % (label, path))

    is_local_path = path.startswith('videodb://') or path.startswith('/') or not path

    if is_local_path:
        choice = xbmcgui.Dialog().select(
            "Smart Library",
            ["🔄  Actualizar series ahora", "🗑️  Eliminar de la libreria"])
        if choice < 0:
            return
        if choice == 0:
            manual_update()
            return
        remove_from_library(label)
        return

    choice = xbmcgui.Dialog().select(
        "Smart Library",
        ["📺  Anadir Serie o Temporada", "🎬  Anadir Pelicula",
         "🗑️  Eliminar de la libreria", "🔄  Actualizar series ahora"])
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

    dp = xbmcgui.DialogProgress()
    dp.create("Smart Library", "%s — buscando capitulos..." % show)
    items = get_items(path, timeout=45)
    if not items:
        dp.close()
        xbmcgui.Dialog().ok("Smart Library",
                            "No se encontro contenido.\nSerie: %s" % show)
        return

    has_dirs = any(is_directory(it) for it in items)
    show_dir = os.path.join(TVSHOWS_DIR, show)
    # La carpeta NO se crea aqui: se crea al escribir el primer episodio.
    # (Si se creaba antes y no se escribia nada, quedaba vacia y Kodi la daba
    # por buena sin anadir la serie.)
    total_created = 0
    last_s_num = None

    # ── Serie completa ────────────────────────────────────────────────────────
    if has_dirs:
        seasons = [it for it in items if is_directory(it)]
        dp.update(0, "%s — %d temporada(s)" % (show, len(seasons)))
        season_data = []
        for k, s in enumerate(seasons):
            if dp.iscanceled():
                break
            spath = sc.normalize_amazon_url(s.get('file', ''))
            dp.update(int((k + 1) / max(len(seasons), 1) * 50),
                      "%s — listando temporada %d de %d" % (show, k + 1, len(seasons)))
            eps = [e for e in get_items(spath, timeout=45) if not sc.is_promo(e)]
            s_num, _ = find_season(s.get('label', ''))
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
            # Solo se registra la temporada si de verdad tiene episodios.
            if created or _season_written(show_dir, show, s_num):
                register_tvshow(show, s_num, spath)
                last_s_num = s_num
            else:
                log("  T%s: sin episodios, no se registra" % s_num)

    # ── Temporada individual ──────────────────────────────────────────────────
    else:
        dp.close()
        s_num = ask("Numero de temporada", s_num_hint or 1, numeric=True)
        if s_num is None:
            s_num = s_num_hint or 1
        episodes = [it for it in items
                    if not is_directory(it) and not sc.is_promo(it)]
        dp.create("Smart Library", "%s — Temporada %s" % (show, s_num))
        total_created = write_episodes(show_dir, show, s_num, episodes,
                                       dp, 0, len(episodes))
        if total_created or _season_written(show_dir, show, s_num):
            register_tvshow(show, s_num, path)
            last_s_num = s_num
        else:
            log("  T%s: sin episodios, no se registra" % s_num)

    dp.close()

    # ── Meter la serie en la biblioteca y comprobar que ha entrado ────────────
    in_lib = False
    if last_s_num is not None and sc.dir_exists(show_dir):
        in_lib = ensure_in_library(show_dir, show)

    if total_created > 0 and in_lib:
        msg = "%s: %d episodio(s) anadidos" % (show, total_created)
        icon = xbmcgui.NOTIFICATION_INFO
    elif total_created > 0:
        msg = "%s: %d escritos, pero Kodi no la ha anadido (mira el log)" % (
            show, total_created)
        icon = xbmcgui.NOTIFICATION_WARNING
    elif in_lib:
        msg = "%s: ya estaba en la biblioteca" % show
        icon = xbmcgui.NOTIFICATION_INFO
    else:
        msg = "%s: sin episodios nuevos" % show
        icon = xbmcgui.NOTIFICATION_INFO
    xbmcgui.Dialog().notification("Smart Library", msg, icon, 5000)
    notify_service()


if __name__ == '__main__':
    main()
