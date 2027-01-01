# -*- coding: utf-8 -*-
"""Smart Library — servicio de actualizacion.

v6.15.0 — cambios de esta version (informe del 1-ene-2027):

  * El codigo comun vive en slcommon.py. El menu contextual ya no lleva una
    copia vieja del actualizador: "Actualizar series ahora" llama a este mismo
    check_and_update().
  * removed_series ya no bloquea series vivas: al anadir una serie se quita de
    la lista y, si aparece en las dos, el check la desbloquea solo.
  * La cache de videoCache.db se recarga en cada pasada (antes se quedaba la
    de la primera vez y lo anadido despues se normalizaba con datos viejos).
  * Guardia de reentrada: no se solapan dos pasadas; las notificaciones se
    atienden en un hilo aparte y no bloquean el xbmc.Monitor.
  * Cortacircuitos por add-on: tras MAX_FALLOS_FUENTE cuelgues se deja de
    llamar a ese add-on en esa pasada.
  * Reintentos de verdad (MAX_RETRIES=2; antes 1 hacia que el bucle no
    reintentara nunca).
  * compatible() compara tramo a tramo: 'season/1' y 'season/10' ya no se
    confunden.
  * Numeracion de episodios sin choques: dos episodios no pueden escribir el
    mismo .strm.
  * Titulos de episodio sin etiquetas [COLOR]/[B] dentro del .nfo.
  * is_amazon() mira el id del add-on, no la palabra 'amazon' en la ruta.
  * Un solo normalizador de titulos (norm_title) para removed_series y para la
    fusion de metadata.json.
  * dir_exists() con barra final (xbmcvfs.exists fallaba con carpetas).
  * sources.xml se escribe escapado y se comprueba por ruta exacta.
  * Los errores JSON-RPC van al log (antes se tragaban sin decir nada).
  * Se guarda la pagina de serie descubierta ('paginas' en metadata.json) para
    no volver a probar 12 candidatos en cada pasada.
  * Resumen al final de cada pasada, y cada serie dentro de su try: una serie
    rota ya no tumba el check entero.
  * Fuera el codigo muerto (series_node, find_series_by_title, _match_title,
    strip_guids, _touch, write_movie_nfo, year_from_title, clean_title,
    find_movie_by_title y los contadores de peliculas que no se usaban).

Las peliculas NO se siguen: al anadirlas se escribe su .strm y su .nfo una vez.
"""

import os
import sys
import threading
import time

import xbmc
import xbmcvfs

try:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE and _HERE not in sys.path:
        sys.path.insert(0, _HERE)
except Exception:                                          # noqa: BLE001
    pass

import slcommon as sc                                        # noqa: E402

log = sc.log
log_aviso = sc.log_aviso

INTERVALO = 6 * 3600          # segundos entre pasadas


# ── Escritura de .strm ────────────────────────────────────────────────────────

def write_episodes(show_dir, show, s_num, episodes):
    """Crea/refresca los .strm de una temporada. Devuelve (nuevos, actualizados)."""
    nuevos = actualizados = nfo_written = 0
    if not episodes:
        return 0, 0
    # La carpeta se crea solo cuando hay episodios que escribir: una carpeta
    # vacia deja la serie a medias en Kodi ("No information found").
    if not sc.ensure_dir(show_dir):
        return 0, 0
    for ep, e_num in sc.numerar_episodios(episodes):
        ep_url = ep.get('file', '') or ''
        if not ep_url:
            continue
        ep_title = sc.episode_title(ep, e_num)
        filepath = os.path.join(show_dir, "%s S%02dE%02d.strm" % (show, s_num, e_num))
        try:
            if not xbmcvfs.exists(filepath):
                with xbmcvfs.File(filepath, 'w') as f:
                    f.write(ep_url)
                log("  + nuevo: %s" % os.path.basename(filepath))
                nuevos += 1
            else:
                with xbmcvfs.File(filepath, 'r') as f:
                    old_url = f.read()
                if old_url.rstrip('\r\n') != ep_url.rstrip('\r\n'):
                    with xbmcvfs.File(filepath, 'w') as f:
                        f.write(ep_url)
                    log("  ~ actualizado: %s" % os.path.basename(filepath))
                    actualizados += 1
            if sc.write_episode_nfo(show_dir, show, s_num, e_num, ep_title):
                nfo_written += 1
        except Exception as exc:                           # noqa: BLE001
            log_aviso("  error escribiendo %s: %s" % (filepath, exc))
    # Tocar la carpeta: Kodi 21 se salta los directorios "sin cambios".
    if nuevos or actualizados or nfo_written:
        try:
            os.utime(show_dir, None)
        except Exception:                                  # noqa: BLE001
            pass
    return nuevos, actualizados


# ── Amazon: resolver temporadas por titulo ────────────────────────────────────

def amazon_seasons_by_title(title):
    """{temporada: ruta} buscando la serie en Amazon por titulo.

    La busqueda de Amazon devuelve las temporadas ("Temporada 1", ...) y el
    nombre de la serie viene en el campo `showtitle` de cada entrada; comparar
    por `label` no encuentra nunca nada.
    """
    want = sc.norm_title(title)
    if not want:
        return {}
    query = title.strip().replace(' ', '+')
    log("  buscando en Amazon por titulo: %r" % title)
    items = sc.list_dir(sc.AMZ_SEARCH + query)
    if not items:
        return {}

    seasons = {}

    def _recoger(pool):
        for it in (pool or []):
            if it.get('filetype') != 'directory':
                continue
            if sc.norm_title(it.get('showtitle')) != want:
                continue
            n = it.get('season')
            if not isinstance(n, int) or n < 1:
                n = sc.season_number(it.get('label')) or sc.season_number(it.get('file'))
            if n is None or n < 1 or n > 99:
                continue
            if n not in seasons:
                # enlace duradero (Watchlist) en vez del de la busqueda
                seasons[n] = sc.normalize_amazon_url(it.get('file'))

    _recoger(items)
    for it in items:
        if it.get('filetype') != 'directory':
            continue
        _recoger(sc.list_dir(it.get('file')))
        if seasons:
            break
    if seasons:
        log("  %s: %d temporada(s) via busqueda" % (title, len(seasons)))
    return seasons


def resolve_amazon_seasons(show, stored):
    """{temporada: ruta} de una serie de Amazon.

    1) Buscar POR TITULO (lista todas las temporadas y descubre las nuevas).
    2) Si la busqueda falla, usar las rutas guardadas tal cual: cada una ya es
       una temporada y se lista directamente.
    """
    seasons = {}
    seasons.update(amazon_seasons_by_title(show))

    if not seasons:
        for s_str, path in (stored or {}).items():
            if not path or not sc.is_amazon(path):
                continue
            try:
                n = int(s_str)
            except (TypeError, ValueError):
                continue
            if n in seasons or n < 1 or n > 99:
                continue
            if sc.list_dir(path):
                seasons[n] = sc.normalize_amazon_url(path)

    if not seasons:
        log("  %s: no se pudo localizar en Amazon" % show)
    return seasons


# ── Resto de fuentes: temporadas nuevas ───────────────────────────────────────

_AJUSTE_FUENTE = {}          # addon -> (tipo, nivel) que funciono en esta pasada


def _series_por_titulo(url_busqueda, show):
    """Lista el buscador del add-on y devuelve paginas de serie con ese titulo."""
    want = sc.norm_title(show)
    if not want:
        return []
    exactas, parecidas = [], []
    for it in sc.list_dir(url_busqueda):
        if it.get('filetype') != 'directory' or not it.get('file'):
            continue
        etiqueta = sc.norm_title(it.get('label'))
        if etiqueta == want:
            exactas.append(it['file'])
        elif etiqueta.startswith(want) and len(etiqueta) <= len(want) + 12:
            parecidas.append(it['file'])
    return (exactas + parecidas)[:3]


def resolve_other_seasons(show, seasons, pista=None):
    """({n: ruta}, pagina_usada) con TODAS las temporadas de una serie no-Amazon.

    `pista` es la pagina de serie descubierta en una pasada anterior (se guarda
    en metadata.json -> 'paginas'): se prueba la primera y, si reconoce las
    temporadas guardadas, no hay que volver a probar 12 candidatos.
    """
    guardadas = {}
    for k, v in (seasons or {}).items():
        if not v or sc.is_amazon(v):
            continue
        try:
            guardadas[int(k)] = v
        except (TypeError, ValueError):
            continue
    if not guardadas:
        return {}, None
    guardadas_paths = [p for p in guardadas.values() if p]
    fuente = sc.fuente_de(guardadas_paths[0])

    candidatos = []
    if pista and pista not in guardadas_paths:
        candidatos.append((('pista', 0, pista)))
    for p in guardadas_paths:
        for cand in sc.padres_de_temporada(p):
            if cand[2] in guardadas_paths:
                continue
            if cand[2] not in [c[2] for c in candidatos]:
                candidatos.append(cand)

    for trozo, plantilla in sc.BUSCADORES:
        if not any(trozo in (p or '') for p in guardadas_paths):
            continue
        q = (show or '').strip().replace(' ', '+')
        if not q:
            continue
        for url in _series_por_titulo(plantilla + q, show):
            if url not in [c[2] for c in candidatos]:
                candidatos.append(('buscador', 0, url))

    acierto = _AJUSTE_FUENTE.get(fuente)
    if acierto:
        candidatos.sort(key=lambda c: 0 if (c[0], c[1]) == acierto else 1)

    mejor = None
    mejor_puntos = 0
    for tipo, nivel, cand in candidatos[:12]:
        halladas = sc.temporadas_en_items(sc.list_dir(cand), 'prop')
        if not halladas:
            continue
        # La pagina tiene que reconocer alguna temporada guardada CON SU MISMA
        # RUTA: asi no se cuela otra serie con el mismo titulo.
        puntos = sc.puntos_pagina(halladas, guardadas)
        if puntos <= 0:
            continue
        if puntos > mejor_puntos:
            mejor_puntos = puntos
            mejor = (tipo, nivel, cand, halladas)
        if puntos == len(set(halladas) & set(guardadas)):
            break

    if not mejor:
        log("  %s: sin pagina de serie reconocible (solo temporadas guardadas)" % show)
        return {}, None
    tipo, nivel, pagina, halladas = mejor
    _AJUSTE_FUENTE[fuente] = (tipo, nivel)
    out = {}
    for n, rutas in halladas.items():
        mejor_ruta = sc.mejor_variante(rutas, guardadas_paths)
        if mejor_ruta:
            out[n] = mejor_ruta
    log("  %s: pagina de la serie -> T%s" % (
        show, ",".join(str(n) for n in sorted(out))))
    return out, pagina


# ── Comprobacion principal ────────────────────────────────────────────────────

def _episodios_de(path):
    """Episodios reales de una temporada (sin carpetas ni promos)."""
    return [e for e in sc.list_dir(path)
            if e.get('filetype') != 'directory' and not sc.is_promo(e.get('label', ''))]


def check_and_update():
    """Revisa todas las series registradas. Devuelve cuantos capitulos cambiaron."""
    t0 = time.time()
    sc.reset_cortacircuitos()
    _AJUSTE_FUENTE.clear()
    sc.amazon_videodata(reset=True)      # la cache de Amazon se rehace en cada pasada

    meta = sc.load_metadata()
    tvshows = meta.get("tvshows", {}) or {}
    paginas = meta.get("paginas") if isinstance(meta.get("paginas"), dict) else {}
    meta_dirty = False

    # Una serie que esta en tvshows Y en removed_series se quedo bloqueada (se
    # borro y se volvio a anadir). Se desbloquea sola.
    removed_norm = {sc.norm_title(x) for x in (meta.get("removed_series", []) or [])}
    for show in list(tvshows):
        if sc.norm_title(show) in removed_norm:
            sc.desmarcar_eliminada(meta, show)
            log("  %s: estaba en removed_series y en tvshows — desbloqueada" % show)
            meta_dirty = True
    if meta_dirty:
        removed_norm = {sc.norm_title(x) for x in (meta.get("removed_series", []) or [])}
        sc.save_metadata(meta)

    total_nuevos = total_actualizados = 0
    revisadas = con_error = 0

    for show, seasons in tvshows.items():
        if sc.norm_title(show) in removed_norm:
            continue
        revisadas += 1
        try:
            show_dir = os.path.join(sc.TVSHOWS_DIR, show)
            stored_amz = {k: v for k, v in (seasons or {}).items() if sc.is_amazon(v)}
            stored_otras = {k: v for k, v in (seasons or {}).items()
                            if v and not sc.is_amazon(v)}
            log("Comprobando: %s" % show)

            if stored_amz:
                live = resolve_amazon_seasons(show, seasons)
                for n, path in sorted(live.items()):
                    key = str(n)
                    if seasons.get(key) != path:
                        seasons[key] = path
                        meta_dirty = True
                    eps = _episodios_de(path)
                    if not eps:
                        log("  T%d: sin episodios" % n)
                        continue
                    log("  T%d: %d episodio(s)" % (n, len(eps)))
                    nv, ac = write_episodes(show_dir, show, n, eps)
                    total_nuevos += nv
                    total_actualizados += ac

            if stored_otras:
                live, pagina = resolve_other_seasons(show, seasons, paginas.get(show))
                if pagina and paginas.get(show) != pagina:
                    paginas[show] = pagina
                    meta["paginas"] = paginas
                    meta_dirty = True
                # Solo se anaden temporadas POSTERIORES a la ultima guardada.
                techo = 0
                for k, v in (seasons or {}).items():
                    if not v or sc.is_amazon(v):
                        continue
                    try:
                        techo = max(techo, int(k))
                    except (TypeError, ValueError):
                        continue
                for n, path in sorted(live.items()):
                    key = str(n)
                    if seasons.get(key) or n <= techo:
                        continue
                    seasons[key] = path
                    meta_dirty = True
                    log("  T%d: TEMPORADA NUEVA (%s)" % (n, path[:60]))

                objetivos = {}
                for k, v in (seasons or {}).items():
                    if not v or sc.is_amazon(v):
                        continue
                    try:
                        objetivos[int(k)] = v
                    except (TypeError, ValueError):
                        continue

                for s_num in sorted(objetivos):
                    season_path = objetivos[s_num]
                    eps = _episodios_de(season_path)
                    if not eps and s_num in live and live[s_num] != season_path:
                        alt = live[s_num]
                        eps = _episodios_de(alt)
                        if eps:
                            log("  T%d: ruta guardada vacia, uso la nueva" % s_num)
                            seasons[str(s_num)] = alt
                            meta_dirty = True
                    if not eps:
                        log("  T%d: sin episodios — %s" % (s_num, season_path[:60]))
                        continue
                    log("  T%d: %d episodio(s)" % (s_num, len(eps)))
                    nv, ac = write_episodes(show_dir, show, s_num, eps)
                    total_nuevos += nv
                    total_actualizados += ac
        except Exception as exc:                           # noqa: BLE001
            con_error += 1
            log_aviso("  %s: error en la comprobacion: %s" % (show, exc))

    if meta_dirty:
        sc.save_metadata(meta)
        log("metadata.json actualizado")

    fallos = sc.fallos_por_fuente()
    log("=== resumen: %d series, %d nuevos, %d actualizados, %d con error, %.0f s%s ==="
        % (revisadas, total_nuevos, total_actualizados, con_error, time.time() - t0,
           (", cuelgues: " + ", ".join("%s x%d" % (k, v) for k, v in fallos.items()))
           if fallos else ""))
    return total_nuevos + total_actualizados


# ── Servicio ──────────────────────────────────────────────────────────────────

class UpdateService(xbmc.Monitor):

    def __init__(self):
        xbmc.Monitor.__init__(self)
        self._lock = threading.Lock()

    def onNotification(self, sender, method, data):
        if sender == sc.ADDON_ID or sc.ADDON_ID in (method or ''):
            if 'Updated' in (method or ''):
                # Este callback corre en el hilo del Monitor: el check se lanza
                # aparte para no bloquearlo (ni solaparse con el periodico).
                log("Notificacion recibida — lanzando check")
                threading.Thread(target=self._run_check,
                                 args=("(notificacion)",), daemon=True).start()

    def _run_check(self, context=""):
        if not self._lock.acquire(blocking=False):
            log("=== Check %s: ya hay una pasada en marcha, se salta ===" % context)
            return
        try:
            log("=== Check %s ===" % context)
            changed = check_and_update()
            if changed > 0:
                log("%d cambio(s) — escaneando libreria" % changed)
                sc.scan_library()
            else:
                log("Sin cambios")
        except Exception as exc:                           # noqa: BLE001
            log_aviso("Error en _run_check: %s" % exc)
        finally:
            log("=== Fin check %s ===" % context)
            self._lock.release()

    def run(self):
        log("Servicio iniciado (v%s)" % sc.ADDON_VERSION)
        if self.waitForAbort(30):
            return
        sc.ensure_library_sources()
        self._run_check("(arranque)")
        while not self.waitForAbort(INTERVALO):
            self._run_check("(periodica)")


if __name__ == '__main__':
    UpdateService().run()
