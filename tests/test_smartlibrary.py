# -*- coding: utf-8 -*-
"""Pruebas de Smart Library sin Kodi (modulos xbmc simulados).

Se ejecuta en el ordenador:
    python3 tests/test_smartlibrary.py

Cubre las funciones puras y una pasada completa de check_and_update() con un
list_dir simulado (series bloqueadas por removed_series, episodios nuevos,
numeracion sin choques, .nfo sin etiquetas de color...).
"""

import json
import os
import shutil
import sys
import tempfile
import types

AQUI = os.path.dirname(os.path.abspath(__file__))
ADDON_DIR = os.path.join(os.path.dirname(AQUI), "script.context.smartlibrary")
sys.path.insert(0, ADDON_DIR)

TMP = tempfile.mkdtemp(prefix="sl-test-")
PROFILE = os.path.join(TMP, "addon_data")
os.makedirs(PROFILE, exist_ok=True)


# ── Modulos falsos de Kodi ────────────────────────────────────────────────────

xbmc = types.ModuleType("xbmc")
xbmc.LOGINFO, xbmc.LOGWARNING, xbmc.LOGERROR = 1, 2, 3
xbmc.LOGS = []
xbmc.log = lambda msg, level=1: xbmc.LOGS.append((level, msg))
xbmc.sleep = lambda ms: None
xbmc.executeJSONRPC = lambda req: json.dumps({"jsonrpc": "2.0", "result": {}, "id": 1})
xbmc.executebuiltin = lambda cmd: None


class Monitor(object):
    def __init__(self):
        pass

    def waitForAbort(self, t=None):
        return True

    def onNotification(self, sender, method, data):
        pass


xbmc.Monitor = Monitor

xbmcaddon = types.ModuleType("xbmcaddon")


class Addon(object):
    def __init__(self, *a, **k):
        pass

    def getAddonInfo(self, what):
        return "6.15.0"


xbmcaddon.Addon = Addon

xbmcvfs = types.ModuleType("xbmcvfs")


def _translate(path):
    return path.replace("special://profile/addon_data/script.context.smartlibrary/",
                        PROFILE + "/").replace("special://profile/",
                                               os.path.join(TMP, ""))


xbmcvfs.translatePath = _translate
xbmcvfs.exists = os.path.exists
xbmcvfs.mkdirs = lambda p: (os.makedirs(p, exist_ok=True) or True)
xbmcvfs.delete = os.remove
xbmcvfs.rmdir = os.rmdir
xbmcvfs.listdir = lambda p: ([d for d in os.listdir(p) if os.path.isdir(os.path.join(p, d))],
                             [f for f in os.listdir(p) if os.path.isfile(os.path.join(p, f))])


class _File(object):
    def __init__(self, path, mode="r"):
        self.path, self.mode, self.f = path, mode, None

    def __enter__(self):
        self.f = open(self.path, self.mode, encoding="utf-8")
        return self

    def __exit__(self, *a):
        self.f.close()
        return False

    def read(self):
        return self.f.read()

    def write(self, data):
        return self.f.write(data)


xbmcvfs.File = _File

xbmcgui = types.ModuleType("xbmcgui")
xbmcgui.NOTIFICATION_INFO = xbmcgui.NOTIFICATION_WARNING = 0
xbmcgui.INPUT_NUMERIC = xbmcgui.INPUT_ALPHANUM = 0
xbmcgui.Dialog = lambda *a, **k: None
xbmcgui.DialogProgress = lambda *a, **k: None

for nombre, mod in (("xbmc", xbmc), ("xbmcaddon", xbmcaddon),
                    ("xbmcvfs", xbmcvfs), ("xbmcgui", xbmcgui)):
    sys.modules[nombre] = mod

import slcommon as sc                     # noqa: E402
import service as svc                     # noqa: E402


# ── Comprobaciones ────────────────────────────────────────────────────────────

fallos = []


def comprobar(nombre, cond, detalle=""):
    if cond:
        print("  ok   %s" % nombre)
    else:
        print("  FALLO %s %s" % (nombre, detalle))
        fallos.append(nombre)


def main():
    print("1) titulos")
    comprobar("norm_title acentos", sc.norm_title("Los Anillos de Poder") == "losanillosdepoder")
    comprobar("norm_title = no distingue Doc/DOC", sc.norm_title("Doc") == sc.norm_title("DOC"))

    print("2) temporadas y episodios")
    comprobar("season temporada 3", sc.season_number("Temporada 3") == 3)
    comprobar("season 1a temporada", sc.season_number("1a temporada") == 1)
    comprobar("season T4", sc.season_number("Serie T4") == 4)
    comprobar("episodio S02E07", sc.episode_number({"label": "S02E07 Algo"}, 0) == 7)
    comprobar("episodio 1x09", sc.episode_number({"label": "1x09 Algo"}, 0) == 9)
    comprobar("episodio por posicion", sc.episode_number({"label": "sin numero"}, 4) == 5)

    print("3) numeracion sin choques")
    eps = [{"label": "Capitulo 1", "episode": 1},
           {"label": "Capitulo 1 bis", "episode": 1},
           {"label": "Capitulo 2", "episode": 2}]
    nums = [n for _ep, n in sc.numerar_episodios(eps)]
    comprobar("sin numeros repetidos", len(nums) == len(set(nums)), str(nums))

    print("4) rutas compatibles")
    comprobar("season/1 no casa con season/10",
              not sc.compatible("plugin://x/season/1", "plugin://x/season/10"))
    comprobar("iguales si casa", sc.compatible("plugin://x/season/1", "plugin://x/season/1"))
    comprobar("padre-hijo si casa",
              sc.compatible("plugin://x/season/1", "plugin://x/season/1/audio/es"))
    guardadas = {1: "plugin://x/season/1"}
    comprobar("pagina de T10 no puntua por T1",
              sc.puntos_pagina({1: ["plugin://x/season/10"]}, guardadas) == 0)
    comprobar("pagina de T1 si puntua",
              sc.puntos_pagina({1: ["plugin://x/season/1"]}, guardadas) == 1)

    print("5) paginas de temporadas")
    items = [
        {"filetype": "directory", "label": "Temporada 1", "file": "plugin://x/?action=season&id=1",
         "season": 1},
        {"filetype": "directory", "label": "Extras", "file": "plugin://x/?action=extras", "season": 2},
        {"filetype": "file", "label": "Episodio 1", "file": "plugin://x/?play=1"},
        {"filetype": "directory", "label": "Basilisk [US Audio]", "file": "plugin://x/?s=4",
         "season": 4},
    ]
    hall = sc.temporadas_en_items(items, "prop")
    comprobar("saca T1 y T4", sorted(hall) == [1, 4], str(sorted(hall)))
    comprobar("descarta Extras", 2 not in hall)

    cands = sc.padres_de_temporada("plugin://p/?action=season&id=9")
    comprobar("padre-query sin temporada aparte no se convierte",
              all("action=series" not in c[2] for c in cands), str(cands))
    cands2 = sc.padres_de_temporada("plugin://p/?action=season&id=9&season=2")
    comprobar("padre-query con temporada aparte si",
              any("action=series" in c[2] for c in cands2), str(cands2))
    cands3 = sc.padres_de_temporada("plugin://p/series/abc/season-1/audio/es")
    comprobar("padres por ruta", len(cands3) >= 2, str(cands3))

    print("6) titulos de episodio limpios")
    comprobar("quita [COLOR]",
              sc.episode_title({"label": "[COLOR yellow]3. Adar[/COLOR]"}, 3) == "Adar",
              sc.episode_title({"label": "[COLOR yellow]3. Adar[/COLOR]"}, 3))

    print("7) is_amazon")
    comprobar("amazon de verdad", sc.is_amazon(sc.AMZ_PLUGIN + "pv/browse/x"))
    comprobar("no por llevar 'amazon' en el titulo",
              not sc.is_amazon("plugin://plugin.video.crunchyroll/Amazon%20Bullies"))

    print("8) removed_series")
    meta = {"tvshows": {"Clevatess": {"1": "plugin://x/1"}}, "removed_series": ["clevatess"]}
    comprobar("desmarcar funciona", sc.desmarcar_eliminada(meta, "Clevatess") is True)
    comprobar("lista vacia", meta["removed_series"] == [])
    disco = {"tvshows": {"A": {"1": "u1"}}, "movies": {"P": "up"}, "removed_series": ["B"]}
    mio = {"tvshows": {"A": {"1": "u1"}, "B": {"1": "ub"}}, "movies": {"P": "up"},
           "removed_series": [], "paginas": {"A": "pag"}}
    fus = sc._merge_meta(disco, mio)
    comprobar("no resucita lo borrado por otro", "B" not in fus["tvshows"],
              str(fus["tvshows"].keys()))
    comprobar("conserva paginas", fus.get("paginas") == {"A": "pag"})
    # si una serie esta en tvshows, su marca de borrada no puede seguir viva
    disco2 = {"tvshows": {}, "movies": {}, "removed_series": ["Clevatess"]}
    mio2 = {"tvshows": {"Clevatess": {"1": "u"}}, "movies": {}, "removed_series": ["Clevatess"]}
    fus2 = sc._merge_meta(disco2, mio2)
    comprobar("la marca de borrada se limpia si la serie esta viva",
              fus2["removed_series"] == [], str(fus2["removed_series"]))

    print("9) fuentes (sources.xml)")
    sc.SOURCES_FILE = os.path.join(TMP, "sources.xml")
    with open(sc.SOURCES_FILE, "w", encoding="utf-8") as f:
        f.write('<sources><video><default pathversion="1"></default></video></sources>')
    sc.ensure_source("/home/x/Vídeos & Copias/TVShows/", "Series")
    sc.ensure_source("/home/x/Vídeos & Copias/TVShows/", "Series")
    txt = open(sc.SOURCES_FILE, encoding="utf-8").read()
    comprobar("escapa el &", "Vídeos &amp; Copias" in txt, txt[:200])
    comprobar("no duplica la fuente", txt.count("<source>") == 1, txt)
    import xml.etree.ElementTree as ET
    comprobar("xml valido", ET.fromstring(txt) is not None)

    print("10) pasada completa con list_dir simulado")
    sc.ADDON_DATA = os.path.join(TMP, "data") + "/"
    sc.LIB_BASE = os.path.join(sc.ADDON_DATA, "Library/")
    sc.TVSHOWS_DIR = os.path.join(sc.LIB_BASE, "TVShows/")
    sc.MOVIES_DIR = os.path.join(sc.LIB_BASE, "Movies/")
    sc.METADATA_FILE = os.path.join(sc.ADDON_DATA, "metadata.json")
    os.makedirs(sc.TVSHOWS_DIR, exist_ok=True)
    os.makedirs(sc.MOVIES_DIR, exist_ok=True)

    CR = "plugin://plugin.video.crunchyroll"
    meta = {
        "tvshows": {
            # serie bloqueada: esta en tvshows y en removed_series
            "Clevatess": {"1": CR + "/series/GT1/GS1"},
            # serie normal con una temporada guardada
            "Otra": {"1": CR + "/series/GT2/GS1"},
        },
        "removed_series": ["Clevatess"],
    }
    with open(sc.METADATA_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    catalogo = {
        # pagina de la serie (para descubrir temporadas nuevas)
        CR + "/series/GT1": [
            {"filetype": "directory", "label": "Temporada 1",
             "file": CR + "/series/GT1/GS1", "season": 1},
            {"filetype": "directory", "label": "Temporada 2",
             "file": CR + "/series/GT1/GS2", "season": 2},
        ],
        CR + "/series/GT2": [
            {"filetype": "directory", "label": "Temporada 1",
             "file": CR + "/series/GT2/GS1", "season": 1},
        ],
        CR + "/series/GT1/GS1": [
            {"filetype": "file", "label": "1. Primer capitulo", "file": "plugin://play/1", "episode": 1},
            {"filetype": "file", "label": "2. Segundo capitulo", "file": "plugin://play/2", "episode": 1},
            {"filetype": "file", "label": "Trailer", "file": "plugin://play/trailer"},
        ],
        CR + "/series/GT1/GS2": [
            {"filetype": "file", "label": "[COLOR blue]1. Nuevo[/COLOR]", "file": "plugin://play/n1",
             "episode": 1},
        ],
        CR + "/series/GT2/GS1": [
            {"filetype": "file", "label": "1. Uno", "file": "plugin://play/o1", "episode": 1},
        ],
    }

    llamadas = []
    sc.list_dir = lambda path: (llamadas.append(path), catalogo.get(path, []))[1]

    cambiados = svc.check_and_update()

    with open(sc.METADATA_FILE, encoding="utf-8") as f:
        meta2 = json.load(f)
    comprobar("desbloquea Clevatess", "Clevatess" not in meta2.get("removed_series", []),
              str(meta2.get("removed_series")))
    comprobar("descubre la T2 de Clevatess", "2" in meta2["tvshows"]["Clevatess"],
              str(meta2["tvshows"]["Clevatess"].keys()))
    comprobar("guarda la pagina de la serie", "Clevatess" in (meta2.get("paginas") or {}),
              str(meta2.get("paginas")))
    dir1 = os.path.join(sc.TVSHOWS_DIR, "Clevatess")
    ficheros = sorted(os.listdir(dir1)) if os.path.isdir(dir1) else []
    comprobar("escribe T1 E1 y E2 sin pisarse",
              "Clevatess S01E01.strm" in ficheros and "Clevatess S01E02.strm" in ficheros, str(ficheros))
    comprobar("escribe la T2", "Clevatess S02E01.strm" in ficheros, str(ficheros))
    comprobar("no escribe el trailer",
              not any("E03" in n for n in ficheros), str(ficheros))
    nfo = open(os.path.join(dir1, "Clevatess S02E01.nfo"), encoding="utf-8").read()
    comprobar("nfo sin etiquetas de color", "[COLOR" not in nfo and "Nuevo" in nfo, nfo)
    url_e2 = open(os.path.join(dir1, "Clevatess S01E02.strm"), encoding="utf-8").read()
    comprobar("guarda la url del segundo episodio", url_e2 == "plugin://play/2", url_e2)
    comprobar("cuenta los cambios", cambiados >= 3, str(cambiados))

    print("11) cortacircuitos")
    sc.reset_cortacircuitos()
    sc._fallos_fuente["plugin.video.lento"] = sc.MAX_FALLOS_FUENTE
    comprobar("fuente bloqueada", sc.fuente_bloqueada("plugin://plugin.video.lento/x"))
    comprobar("fuente normal no", not sc.fuente_bloqueada("plugin://plugin.video.amazon-test/x"))

    print()
    if fallos:
        print("FALLARON %d: %s" % (len(fallos), ", ".join(fallos)))
    else:
        print("TODAS LAS PRUEBAS OK")
    shutil.rmtree(TMP, ignore_errors=True)
    return 1 if fallos else 0


if __name__ == "__main__":
    sys.exit(main())
