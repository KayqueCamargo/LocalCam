#!/usr/bin/env python3
"""
Tela de configuração + orquestrador do go2rtc, só com biblioteca padrão do Python.
Roda com: py app.py                   (abre o navegador quando estiver pronto)
          py app.py --segundo-plano   (não abre nada; usado ao iniciar com o Windows)
Abre http://localhost:8766/ para configurar as câmeras (Tapo e DVR JFL/Hikvision).
Depois de salvar, a grade de vídeo fica em http://localhost:1984/ (e no celular/TV pelo IP do PC).
O go2rtc escuta só neste computador; quem atende a rede é este programa (portas 1984 e 8443).
"""
import ipaddress
import json
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import atexit
import urllib.request
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import onvif

DIR = Path(__file__).resolve().parent

if sys.stdout is None:  # pythonw (sem janela): o que seria impresso vai para o app.log
    sys.stdout = sys.stderr = open(DIR / "app.log", "w", encoding="utf-8", buffering=1)
else:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

YAML_PATH = DIR / "go2rtc.yaml"
CAMERAS_PATH = DIR / "cameras.json"
CAMERAS_JS_PATH = DIR / "web" / "cameras.generated.js"
BIN_DIR = DIR / "bin"
GO2RTC_EXE = BIN_DIR / ("go2rtc.exe" if platform.system() == "Windows" else "go2rtc")

PORTA_CONFIG = 8766
PORTA_VIDEO = 1984   # grade de vídeo (HTTP)
PORTA_HTTPS = 8443   # a mesma grade em HTTPS: o navegador do celular só libera o microfone assim
PORTA_GO2RTC = 1985  # go2rtc, só para este computador
CERT_PATH = BIN_DIR / "https.crt"
CHAVE_PATH = BIN_DIR / "https.key"

_go2rtc_proc = None
_go2rtc_ip = None  # IP do PC quando o go2rtc subiu
_lock = threading.Lock()
_lock_dados = threading.Lock()


# --------------------------------------------------------------------------
# Dados
# --------------------------------------------------------------------------

def carregar_cameras():
    if not CAMERAS_PATH.exists():
        return []
    try:
        return json.loads(CAMERAS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def salvar_cameras(cams):
    CAMERAS_PATH.write_text(json.dumps(cams, ensure_ascii=False, indent=2), encoding="utf-8")


def senhas_atuais_do_yaml():
    """Lê o go2rtc.yaml existente e devolve {id: (usuario, senha_decodificada)} pra reaproveitar
    senhas não reenviadas na edição."""
    resultado = {}
    if not YAML_PATH.exists():
        return resultado
    texto = YAML_PATH.read_text(encoding="utf-8")
    # bloco "  tapo1:\n    - rtsp://user:pass@ip:554/..."
    for m in re.finditer(r'^  (\w+):\n    - rtsp://([^:]+):([^@]+)@', texto, re.MULTILINE):
        cam_id, user, senha_cod = m.group(1), m.group(2), m.group(3)
        if cam_id.endswith("_leve"):
            continue
        resultado[cam_id] = (unquote(user), unquote(senha_cod))
    return resultado


def senhas_conta_do_yaml():
    """{id: senha da conta Tapo} das câmeras com "segurar para falar" ligado."""
    if not YAML_PATH.exists():
        return {}
    texto = YAML_PATH.read_text(encoding="utf-8")
    return {m.group(1): unquote(m.group(2))
            for m in re.finditer(r'^  (\w+)_fala:\n    - tapo://([^@\s]+)@', texto, re.MULTILINE)}


def proximo_id(cams, tipo, canal=None):
    usados = {c["id"] for c in cams}
    if tipo == "dvr" and f"dvr{canal}" not in usados:
        return f"dvr{canal}"
    n = 1
    while f"{tipo}{n}" in usados:
        n += 1
    return f"{tipo}{n}"


def validar(dados):
    """Confere o que veio do formulário. Devolve a mensagem de erro, ou None se estiver certo."""
    if dados.get("tipo") not in ("tapo", "dvr"):
        return "Tipo de câmera inválido."
    if not str(dados.get("nome") or "").strip() or not str(dados.get("usuario") or "").strip():
        return "Preencha nome e usuário."
    try:
        ip = ipaddress.ip_address(str(dados.get("ip")))
    except ValueError:
        return "IP inválido."
    if ip.version != 4 or not ip.is_private:
        return "Use o IP da câmera na rede local (ex: 192.168.1.50)."
    if dados["tipo"] == "dvr" and dados.get("canal") not in range(1, 65):
        return "Canal do DVR inválido."
    if dados.get("id") and not re.fullmatch(r"\w+", str(dados["id"])):
        return "Câmera inválida."
    return None


def gerar_yaml(cams, senhas_por_id, contas):
    linhas = []
    for c in cams:
        cid = c["id"]
        user, senha = senhas_por_id.get(cid, ("", ""))
        user, senha_cod = quote(user, safe=""), quote(senha, safe="")
        ip = c["ip"]
        if c["tipo"] == "tapo":
            linhas.append(f"  {cid}:")
            linhas.append(f"    - rtsp://{user}:{senha_cod}@{ip}:554/stream1")
            linhas.append(f"  {cid}_leve:")
            linhas.append(f"    - rtsp://{user}:{senha_cod}@{ip}:554/stream2")
            if contas.get(cid):
                # protocolo próprio da Tapo (o mesmo do app oficial): é o que leva a voz até a câmera
                linhas.append(f"  {cid}_fala:")
                linhas.append(f"    - tapo://{quote(contas[cid], safe='')}@{ip}")
        else:  # dvr
            canal = c.get("canal", 1)
            linhas.append(f"  {cid}:")
            linhas.append(f"    - rtsp://{user}:{senha_cod}@{ip}:554/Streaming/Channels/{canal}01")
            linhas.append(f"  {cid}_leve:")
            linhas.append(f"    - rtsp://{user}:{senha_cod}@{ip}:554/Streaming/Channels/{canal}02")

    corpo = "\n".join(linhas) if linhas else "  {}"
    # A API do go2rtc (/api/streams, /api/config...) entrega as senhas das câmeras a quem pedir:
    # ela escuta só neste computador e só libera a página e o canal de vídeo (/api/ws). A rede
    # fala com o app.py, que repassa. O WebRTC escuta só no IP da rede local: com ":porta" o
    # go2rtc abre também em IPv6, onde o PC costuma ter endereço público, alcançável de fora.
    ip = ip_local()
    yaml = f"""app:
  modules: [api, ws, http, rtsp, webrtc, mp4, mjpeg]

api:
  listen: "127.0.0.1:{PORTA_GO2RTC}"
  static_dir: web
  allow_paths: ["/", "/api/ws"]

rtsp:
  listen: ""

streams:
{corpo}

webrtc:
  listen: "{ip}:8555"
  ice_servers: []
"""
    YAML_PATH.write_text(yaml, encoding="utf-8")


def gerar_viewer(cams, contas=None):
    """Escreve web/cameras.generated.js — nunca mexe no index.html (que fica genérico
    e vai pro Git). Este arquivo .js é ignorado pelo Git (guarda nomes/IDs reais)."""
    contas = senhas_conta_do_yaml() if contas is None else contas
    itens = ",\n".join(
        f'  {{ id: "{c["id"]}", tipo: "{c["tipo"]}", nome: {json.dumps(c["nome"], ensure_ascii=False)}, '
        f'alta: "{c["id"]}", leve: "{c["id"]}_leve", fala: {"true" if contas.get(c["id"]) else "false"} }}'
        for c in cams
    )
    conteudo = (
        "// Gerado automaticamente pelo app.py — não edite à mão.\n"
        f"export const CAMERAS = [\n{itens}{',' if itens else ''}\n];\n"
    )
    CAMERAS_JS_PATH.write_text(conteudo, encoding="utf-8")


def aplicar(cams):
    """Grava yaml + viewer e (re)inicia o go2rtc."""
    senhas = senhas_atuais_do_yaml()
    contas = senhas_conta_do_yaml()
    for c in cams:
        if c.get("_senha_conta"):
            contas[c["id"]] = c["_senha_conta"]
        if c.pop("_sem_conta", None) or c["tipo"] != "tapo":
            contas.pop(c["id"], None)
        c.pop("_senha_conta", None)
        if c.get("_senha_nova"):
            senhas[c["id"]] = (c["usuario"], c["_senha_nova"])
        elif c["id"] in senhas:  # trocou só o usuário: mantém a senha guardada
            senhas[c["id"]] = (c["usuario"], senhas[c["id"]][1])
        c.pop("_senha_nova", None)
    gerar_yaml(cams, senhas, contas)
    gerar_viewer(cams, contas)
    reiniciar_go2rtc()


def _nome_pacote_go2rtc():
    sistema = platform.system()
    maquina = platform.machine().lower()
    if sistema == "Windows":
        return "go2rtc_win64.zip" if "64" in maquina else "go2rtc_win32.zip"
    if sistema == "Linux":
        return "go2rtc_linux_arm64" if "aarch64" in maquina or "arm64" in maquina else "go2rtc_linux_amd64"
    if sistema == "Darwin":
        return "go2rtc_mac_arm64" if "arm" in maquina else "go2rtc_mac_amd64"
    return None


def garantir_go2rtc():
    """Baixa o go2rtc.exe (binário único, MIT) do GitHub na primeira vez que falta,
    pra não exigir nenhum passo manual de instalação."""
    if GO2RTC_EXE.exists():
        return True
    pacote = _nome_pacote_go2rtc()
    if not pacote:
        print("Não reconheci seu sistema automaticamente.")
        print("Baixe manualmente em https://github.com/AlexxIT/go2rtc/releases e coloque em bin/")
        return False
    print(f"go2rtc não encontrado — baixando ({pacote})...")
    BIN_DIR.mkdir(exist_ok=True)
    try:
        with urllib.request.urlopen(
            "https://api.github.com/repos/AlexxIT/go2rtc/releases/latest", timeout=15
        ) as r:
            info = json.loads(r.read())
        asset = next((a for a in info["assets"] if a["name"] == pacote), None)
        if not asset:
            raise RuntimeError(f"pacote {pacote} não está na última versão publicada")
        baixado = BIN_DIR / pacote
        urllib.request.urlretrieve(asset["browser_download_url"], baixado)
        if pacote.endswith(".zip"):
            with zipfile.ZipFile(baixado) as z:
                z.extractall(BIN_DIR)
            baixado.unlink()
        else:
            baixado.rename(GO2RTC_EXE)
            GO2RTC_EXE.chmod(GO2RTC_EXE.stat().st_mode | 0o111)  # sem efeito no Windows
        print(f"go2rtc baixado em {GO2RTC_EXE}")
        return True
    except Exception as e:
        print(f"Falha ao baixar o go2rtc automaticamente: {e}")
        print("Baixe manualmente em https://github.com/AlexxIT/go2rtc/releases e coloque em bin/")
        return False


def _amarrar_ao_app(proc):
    """Windows: faz o go2rtc fechar junto com este programa, mesmo se ele for encerrado à força.
    Sem isso sobra um go2rtc solto segurando a porta de vídeo."""
    global _job
    if platform.system() != "Windows":
        return
    import ctypes
    from ctypes import wintypes as w

    class Basico(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", w.DWORD),
                    ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", w.DWORD),
                    ("f", ctypes.c_size_t), ("g", w.DWORD), ("h", w.DWORD)]

    class Estendido(ctypes.Structure):
        _fields_ = [("Basico", Basico), ("io", ctypes.c_uint64 * 6), ("mem", ctypes.c_size_t * 4)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = w.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, w.LPCWSTR]
    k.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
    k.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    if _job is None:
        _job = k.CreateJobObjectW(None, None)
        info = Estendido()
        info.Basico.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        k.SetInformationJobObject(_job, 9, ctypes.byref(info), ctypes.sizeof(info))
    k.AssignProcessToJobObject(_job, int(proc._handle))


_job = None


def vigiar_go2rtc():
    """Roda sempre: sobe o go2rtc de novo se ele cair, ou se o IP do PC mudar (ao ligar o
    computador, por exemplo, o programa pode abrir antes de a rede estar pronta). A cada
    minuto também confere se alguma câmera mudou de IP."""
    voltas = 3
    while True:
        time.sleep(10)
        voltas += 1
        if voltas % 6 == 0:
            try:
                conferir_ips()
            except Exception as e:
                print(f"conferir IPs: {e}")
        try:
            if not _go2rtc_proc:
                continue
            ip = ip_local()
            caiu = _go2rtc_proc.poll() is not None
            if caiu or (ip != _go2rtc_ip and ip != "127.0.0.1"):
                print("go2rtc caiu, subindo de novo" if caiu else "rede mudou, reiniciando o go2rtc")
                with _lock_dados:
                    aplicar(carregar_cameras())  # regrava o yaml com o IP atual
        except Exception as e:
            print(f"vigia do go2rtc: {e}")


def reiniciar_go2rtc():
    global _go2rtc_proc, _go2rtc_ip
    with _lock:
        if _go2rtc_proc and _go2rtc_proc.poll() is None:
            _go2rtc_proc.terminate()
            try:
                _go2rtc_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _go2rtc_proc.kill()
        if not GO2RTC_EXE.exists() and not garantir_go2rtc():
            print("AVISO: go2rtc indisponível — não deu pra iniciar a grade de vídeo.")
            return
        if not CAMERAS_PATH.exists() or not carregar_cameras():
            _go2rtc_proc = None
            return  # nada configurado ainda, não sobe à toa
        _go2rtc_ip = ip_local()
        _go2rtc_proc = subprocess.Popen(
            [str(GO2RTC_EXE), "-config", str(YAML_PATH)],
            cwd=str(DIR),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _amarrar_ao_app(_go2rtc_proc)
        print(f"go2rtc iniciado (PID {_go2rtc_proc.pid})")


def parar_go2rtc():
    global _go2rtc_proc
    if _go2rtc_proc and _go2rtc_proc.poll() is None:
        _go2rtc_proc.terminate()


atexit.register(parar_go2rtc)


def ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def testar_porta(ip, porta=554, timeout=1.5):
    try:
        with socket.create_connection((ip, porta), timeout=timeout):
            return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# Correção automática de IP: cada câmera é reconhecida pelo endereço físico (MAC), que não
# muda. Se o roteador der outro IP a ela, o programa acha e corrige sozinho.
# --------------------------------------------------------------------------

_RE_MAC = re.compile(r"\b([0-9a-fA-F]{1,2}(?:[-:][0-9a-fA-F]{1,2}){5})\b")
_RE_IP = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
_ultima_busca = 0.0


def tabela_arp():
    """{ip: mac} dos aparelhos que este computador viu na rede há pouco."""
    try:
        if platform.system() != "Windows" and Path("/proc/net/arp").exists():
            saida = Path("/proc/net/arp").read_text()
        else:
            saida = subprocess.run(
                ["arp", "-a"] if platform.system() == "Windows" else ["arp", "-an"],
                capture_output=True, timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout.decode("ascii", "ignore")
    except Exception:
        return {}
    tabela = {}
    for linha in saida.splitlines():
        ip, mac = _RE_IP.search(linha), _RE_MAC.search(linha)
        if not (ip and mac):
            continue
        mac = ":".join(p.zfill(2) for p in re.split("[-:]", mac.group(1).lower()))
        if mac not in ("ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00") and not mac.startswith("01:00:5e"):
            tabela[ip.group(1)] = mac
    return tabela


def cutucar_rede():
    """Manda um pacote vazio a cada endereço da rede local: o sistema precisa descobrir o MAC
    de cada um para enviar, e com isso a tabela ARP fica completa."""
    base = ip_local().rsplit(".", 1)[0]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for n in range(1, 255):
            try:
                s.sendto(b"", (f"{base}.{n}", 9))
            except OSError:
                pass
    time.sleep(3)


def conferir_ips():
    global _ultima_busca
    with _lock_dados:
        cams = carregar_cameras()
        grupos = {}
        for c in cams:
            grupos.setdefault(c["ip"], []).append(c)  # canais do mesmo DVR dividem o IP
        if not grupos:
            return
        with ThreadPoolExecutor(16) as pool:
            responde = dict(zip(grupos, pool.map(testar_porta, grupos)))
        arp = tabela_arp()
        aprendeu, sumidos = False, {}
        for ip, lista in grupos.items():
            mac_agora = arp.get(ip) if responde[ip] else None
            conhecido = next((c["mac"] for c in lista if c.get("mac")), None)
            if not conhecido:
                if mac_agora:
                    for c in lista:
                        c["mac"] = mac_agora
                    aprendeu = True
            elif not responde[ip] or mac_agora != conhecido:
                sumidos[conhecido] = ip  # não responde, ou outro aparelho pegou o IP dela
        mudou = False
        if sumidos:
            achados = {m: i for i, m in arp.items() if m in sumidos}
            if len(achados) < len(sumidos) and time.monotonic() - _ultima_busca > 300:
                _ultima_busca = time.monotonic()
                cutucar_rede()
                achados = {m: i for i, m in tabela_arp().items() if m in sumidos}
            for mac, novo in achados.items():
                antigo = sumidos[mac]
                if novo != antigo and testar_porta(novo):
                    for c in grupos[antigo]:
                        c["ip"] = novo
                    print(f"Câmera mudou de IP ({antigo} -> {novo}); corrigido sozinho.")
                    mudou = True
        if mudou:
            salvar_cameras(cams)
            aplicar(cams)
        elif aprendeu:
            salvar_cameras(cams)


_estado_cache = (0.0, {})


def estado_das_cameras():
    """{id: está respondendo?}. Só testa quando alguém está com a grade aberta, e no máximo a
    cada 10 s. Canais do mesmo DVR dividem um único teste."""
    global _estado_cache
    quando, estado = _estado_cache
    cams = carregar_cameras()
    if time.monotonic() - quando < 10 and set(estado) == {c["id"] for c in cams}:
        return estado
    ips = sorted({c["ip"] for c in cams})
    with ThreadPoolExecutor(16) as pool:
        vivos = dict(zip(ips, pool.map(testar_porta, ips)))
    estado = {c["id"]: vivos[c["ip"]] for c in cams}
    _estado_cache = (time.monotonic(), estado)
    return estado


# --------------------------------------------------------------------------
# Controle de movimento (ONVIF)
# --------------------------------------------------------------------------

_paradas = {}  # {id da câmera: Timer que manda parar}
_lock_paradas = threading.Lock()


def camera_onvif(cid):
    cam = next((c for c in carregar_cameras() if c["id"] == cid and c["tipo"] == "tapo"), None)
    if not cam:
        raise onvif.ErroOnvif("esta câmera não tem controle de movimento")
    usuario, senha = senhas_atuais_do_yaml().get(cid, (cam["usuario"], ""))
    return onvif.Camera(cam["ip"], usuario, senha)


def _parar_sozinha(cam):
    try:
        cam.parar()
    except onvif.ErroOnvif as e:
        print(f"parar câmera: {e}")


def comando_ptz(dados):
    cid, acao = str(dados.get("id")), dados.get("acao")
    cam = camera_onvif(cid)
    if acao in ("mover", "parar"):
        with _lock_paradas:
            if cid in _paradas:
                _paradas.pop(cid).cancel()
            if acao == "mover":
                # se o celular perder a rede com o botão apertado, a câmera para sozinha
                _paradas[cid] = threading.Timer(1.5, _parar_sozinha, [cam])
                _paradas[cid].daemon = True
                _paradas[cid].start()
    if acao == "mover":
        x, y = (max(-1.0, min(1.0, float(dados.get(k, 0)))) for k in ("x", "y"))
        cam.mover(x, y)
    elif acao == "parar":
        cam.parar()
    elif acao == "ir":
        cam.ir_para(str(dados["token"]))
    elif acao == "salvar":
        nome = str(dados.get("nome") or "").strip()[:30]
        if not nome:
            raise ValueError("dê um nome para a posição")
        cam.salvar_posicao(nome)
    elif acao == "apagar":
        cam.apagar_posicao(str(dados["token"]))
    else:
        raise ValueError("comando desconhecido")
    return cam.posicoes() if acao in ("salvar", "apagar") else None


# --------------------------------------------------------------------------
# HTTPS (certificado próprio, gerado uma vez com o openssl)
# --------------------------------------------------------------------------

def garantir_certificado():
    if CERT_PATH.exists() and CHAVE_PATH.exists():
        return True
    candidatos = [shutil.which("openssl")]
    if platform.system() == "Windows":  # o Git para Windows traz um openssl
        candidatos += [r"C:\Program Files\Git\mingw64\bin\openssl.exe",
                       r"C:\Program Files\Git\usr\bin\openssl.exe"]
    openssl = next((c for c in candidatos if c and Path(c).exists()), None)
    if not openssl:
        print("openssl não encontrado: sem HTTPS, o microfone só funciona neste computador.")
        return False
    BIN_DIR.mkdir(exist_ok=True)
    try:
        subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
             "-subj", "/CN=LocalCam", "-keyout", str(CHAVE_PATH), "-out", str(CERT_PATH)],
            capture_output=True, timeout=60, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return True
    except Exception as e:
        print(f"Não deu pra gerar o certificado HTTPS: {e}")
        return False


# --------------------------------------------------------------------------
# Iniciar junto com o Windows
# --------------------------------------------------------------------------

_CHAVE_INICIO = r"Software\Microsoft\Windows\CurrentVersion\Run"


def inicio_automatico():
    """True/False, ou None quando o sistema não é Windows."""
    if platform.system() != "Windows":
        return None
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _CHAVE_INICIO) as k:
            return str(Path(__file__).resolve()) in winreg.QueryValueEx(k, "LocalCam")[0]
    except OSError:
        return False


def definir_inicio_automatico(ativo):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _CHAVE_INICIO, 0, winreg.KEY_SET_VALUE) as k:
        if ativo:
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            winreg.SetValueEx(k, "LocalCam", 0, winreg.REG_SZ,
                              f'"{pythonw}" "{Path(__file__).resolve()}" --segundo-plano')
        else:
            try:
                winreg.DeleteValue(k, "LocalCam")
            except FileNotFoundError:
                pass


# --------------------------------------------------------------------------
# Página de configuração (HTML embutido, sem dependência externa)
# --------------------------------------------------------------------------

PAGINA = """<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Configurar câmeras</title>
<style>
  :root {
    color-scheme: dark;
    --bg: #0b0d10; --card: #141821; --borda: #262c38; --borda-clara: #323a49;
    --texto: #e8eaed; --texto-fraco: #8d97a8; --azul: #2d7dfb; --azul-escuro: #1f5fd1;
    --verde: #3fb950; --vermelho: #f85149; --vermelho-escuro: #932b2b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--texto);
    font-family: -apple-system, system-ui, "Segoe UI", sans-serif;
    padding: 24px 20px 60px; max-width: 760px; margin-inline: auto; line-height: 1.4;
  }
  .topo { display: flex; align-items: center; gap: 12px; margin-bottom: 20px; }
  .topo .icone { font-size: 30px; line-height: 1; }
  .topo h1 { font-size: 20px; margin: 0; }
  .topo p { margin: 2px 0 0; font-size: 13px; color: var(--texto-fraco); }

  .status {
    background: var(--card); border: 1px solid var(--borda); border-radius: 12px;
    padding: 14px 18px; margin-bottom: 22px; font-size: 14px; display: flex;
    flex-wrap: wrap; align-items: center; gap: 8px 16px;
  }
  .status a { color: var(--azul); text-decoration: none; }
  .status a:hover { text-decoration: underline; }
  .bolinha { display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-right: 6px; vertical-align: middle; }
  .bolinha.ok { background: var(--verde); box-shadow: 0 0 6px var(--verde); }
  .bolinha.erro { background: var(--vermelho); }
  .status .separador { color: var(--borda-clara); }
  .status .linha-secundaria { flex-basis: 100%; font-size: 12.5px; color: var(--texto-fraco); }

  h2.titulo-secao { font-size: 13px; text-transform: uppercase; letter-spacing: .05em; color: var(--texto-fraco); margin: 0 0 10px 2px; font-weight: 600; }

  .cam {
    background: var(--card); border: 1px solid var(--borda); border-radius: 12px;
    padding: 12px 14px; margin-bottom: 8px; display: flex; align-items: center; gap: 12px;
    transition: border-color .15s;
  }
  .cam:hover { border-color: var(--borda-clara); }
  .cam .avatar {
    width: 38px; height: 38px; border-radius: 9px; background: #1c2230; display: flex;
    align-items: center; justify-content: center; font-size: 18px; flex-shrink: 0;
  }
  .cam .info { flex: 1; min-width: 0; }
  .cam .info b { display: block; font-size: 15px; font-weight: 600; }
  .cam .info span { color: var(--texto-fraco); font-size: 12.5px; }
  .cam .acoes { display: flex; gap: 6px; flex-shrink: 0; }
  .cam .acoes button { margin: 0; padding: 7px 12px; font-size: 13px; }
  .alca { cursor: grab; color: #4a5263; font-size: 18px; padding: 0 4px; user-select: none; touch-action: none; flex-shrink: 0; }
  .alca:active { cursor: grabbing; }
  .cam.arrastando { opacity: .35; }
  .cam.sobre-linha-cima { border-top: 2px solid var(--azul); }
  .cam.sobre-linha-baixo { border-bottom: 2px solid var(--azul); }
  .vazio { color: var(--texto-fraco); font-size: 14px; padding: 18px 4px; }

  form {
    background: var(--card); border: 1px solid var(--borda); border-radius: 12px;
    padding: 20px; margin-top: 26px;
  }
  form h3 { margin: 0 0 4px; font-size: 16px; }
  .campos { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 0 14px; }
  .campo-largo { grid-column: 1 / -1; }
  label { display: block; margin-top: 14px; font-size: 12.5px; color: var(--texto-fraco); font-weight: 500; }
  label .dica { color: #5b6472; font-weight: 400; }
  input, select {
    width: 100%; padding: 10px 11px; margin-top: 5px; border-radius: 8px;
    border: 1px solid #30363d; background: var(--bg); color: var(--texto); font-size: 14px;
    transition: border-color .15s;
  }
  input:focus, select:focus { outline: none; border-color: var(--azul); }
  select { appearance: none; background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='14' height='14' viewBox='0 0 24 24' fill='none' stroke='%238d97a8' stroke-width='2'%3E%3Cpath d='M6 9l6 6 6-6'/%3E%3C/svg%3E"); background-repeat: no-repeat; background-position: right 10px center; padding-right: 30px; }
  button {
    background: var(--azul); color: white; border: none; border-radius: 8px;
    padding: 10px 18px; font-size: 14px; font-weight: 600; cursor: pointer; margin-top: 18px;
    transition: background .15s;
  }
  button:hover { background: var(--azul-escuro); }
  button.secundario { background: #262c38; }
  button.secundario:hover { background: #313847; }
  button.perigo { background: transparent; color: var(--vermelho); border: 1px solid #4a2626; }
  button.perigo:hover { background: var(--vermelho-escuro); color: white; }
  .linha-botoes { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  #campoCanal { display: none; }
  .em-linha { display: flex; align-items: center; gap: 8px; }
  .em-linha input { width: auto; margin: 0; }
  .inicio { display: flex; align-items: center; gap: 10px; margin: -8px 2px 22px; font-size: 14px; color: var(--texto); cursor: pointer; }
  .inicio[hidden] { display: none; }
  .inicio input { width: 18px; height: 18px; margin: 0; accent-color: var(--azul); }
  .ok { color: var(--verde); } .erro { color: var(--vermelho); }
  #msg { font-size: 13px; }
</style>
</head>
<body>
<div class="topo">
  <div class="icone">📷</div>
  <div>
    <h1>Configurar câmeras</h1>
    <p>Tapo e DVR, só na rede local — sem nuvem, sem app de terceiro</p>
  </div>
</div>
<div class="status" id="status">Carregando...</div>
<label class="inicio" id="linhaInicio" hidden><input type="checkbox" id="inicio"> Iniciar junto com o Windows, em segundo plano (sem precisar abrir nada)</label>

<h2 class="titulo-secao">Câmeras cadastradas</h2>
<div id="lista"></div>

<form id="form">
  <h3 id="tituloForm">Adicionar câmera</h3>
  <input type="hidden" id="id" value="">
  <div class="campos">
    <div class="campo-largo">
      <label>Tipo</label>
      <select id="tipo">
        <option value="tapo">📷 Câmera Tapo</option>
        <option value="dvr">🖥️ Canal do DVR (JFL / Hikvision)</option>
      </select>
    </div>
    <div class="campo-largo" id="campoCanal">
      <label>Número do canal no DVR (1 a 4)</label>
      <input type="number" id="canal" min="1" max="16" value="1">
    </div>
    <div>
      <label>Nome para exibir</label>
      <input type="text" id="nome" placeholder="Ex: Garagem">
    </div>
    <div>
      <label>IP na rede local</label>
      <input type="text" id="ip" placeholder="Ex: 192.168.1.50">
    </div>
    <div>
      <label>Usuário</label>
      <input type="text" id="usuario" placeholder="admin" autocomplete="off">
    </div>
    <div>
      <label>Senha <span class="dica" id="dicaSenha" style="display:none">(em branco mantém a atual)</span></label>
      <input type="password" id="senha" autocomplete="new-password">
    </div>
    <div class="campo-largo" id="campoConta">
      <label>Senha da conta Tapo <span class="dica">(opcional, só para "segurar para falar": é a senha do login no app Tapo)</span> <span class="dica" id="dicaConta" style="display:none">· em branco mantém a atual</span></label>
      <input type="password" id="senhaConta" autocomplete="new-password">
      <label class="em-linha" id="linhaApagarConta" style="display:none"><input type="checkbox" id="apagarConta"> Apagar a senha da conta guardada (desliga o falar)</label>
    </div>
  </div>
  <div class="linha-botoes">
    <button type="submit">Salvar e aplicar</button>
    <button type="button" class="secundario" id="cancelar" style="display:none">Cancelar edição</button>
    <span id="msg"></span>
  </div>
</form>

<script>
const tipoSel = document.getElementById("tipo");
const campoCanal = document.getElementById("campoCanal");
const campoConta = document.getElementById("campoConta");
function mostrarCamposDoTipo() {
  campoCanal.style.display = tipoSel.value === "dvr" ? "block" : "none";
  campoConta.style.display = tipoSel.value === "tapo" ? "block" : "none";
}
tipoSel.addEventListener("change", mostrarCamposDoTipo);

let emArrasto = false;

function limparLinhasDrag() {
  document.querySelectorAll(".cam").forEach(el => el.classList.remove("sobre-linha-cima", "sobre-linha-baixo"));
}

async function salvarOrdem() {
  const ids = [...document.getElementById("lista").querySelectorAll(".cam")].map(el => el.dataset.id);
  await fetch("/api/ordem", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(ids) });
}

async function carregarTudo() {
  if (emArrasto) return; // não redesenha a lista enquanto está arrastando
  const [cams, status] = await Promise.all([
    fetch("/api/cameras").then(r => r.json()),
    fetch("/api/status").then(r => r.json()),
  ]);
  const lista = document.getElementById("lista");
  lista.innerHTML = cams.length ? "" : '<p class="vazio">Nenhuma câmera cadastrada ainda — adicione uma no formulário abaixo.</p>';
  cams.forEach(c => {
    const div = document.createElement("div");
    div.className = "cam";
    div.draggable = true;
    div.dataset.id = c.id;
    div.innerHTML = `<span class="alca" title="Arraste para reordenar">⠿</span>
      <div class="avatar">${c.tipo === "dvr" ? "🖥️" : "📷"}</div>
      <div class="info"><b></b><span></span></div>
      <div class="acoes"><button class="secundario" data-editar>Editar</button><button class="perigo" data-remover>Remover</button></div>`;
    div.querySelector("b").textContent = c.nome;
    div.querySelector(".info span").textContent = (c.tipo === "dvr" ? `DVR canal ${c.canal} · ` : "Tapo · ") + c.ip + (c.fala ? " · falar ligado" : "");
    div.querySelector("[data-editar]").onclick = () => editar(c);
    div.querySelector("[data-remover]").onclick = () => remover(c.id, c.nome);

    div.addEventListener("dragstart", (e) => {
      emArrasto = true;
      div.classList.add("arrastando");
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", c.id);
    });
    div.addEventListener("dragover", (e) => {
      e.preventDefault();
      limparLinhasDrag();
      const meio = div.getBoundingClientRect().top + div.getBoundingClientRect().height / 2;
      div.classList.add(e.clientY < meio ? "sobre-linha-cima" : "sobre-linha-baixo");
    });
    div.addEventListener("drop", (e) => {
      e.preventDefault();
      const idArrastado = e.dataTransfer.getData("text/plain");
      const elArrastado = lista.querySelector(`[data-id="${idArrastado}"]`);
      if (!elArrastado || elArrastado === div) { limparLinhasDrag(); return; }
      const meio = div.getBoundingClientRect().top + div.getBoundingClientRect().height / 2;
      lista.insertBefore(elArrastado, e.clientY < meio ? div : div.nextSibling);
      limparLinhasDrag();
    });
    div.addEventListener("dragend", () => {
      div.classList.remove("arrastando");
      limparLinhasDrag();
      salvarOrdem().finally(() => { emArrasto = false; });
    });

    lista.appendChild(div);
  });

  const s = document.getElementById("status");
  const corGo2rtc = status.go2rtc_rodando ? "ok" : "erro";
  s.innerHTML = `
    <span><span class="bolinha ${corGo2rtc}"></span>go2rtc ${status.go2rtc_rodando ? "rodando" : "parado"}</span>
    ${status.go2rtc_rodando
      ? `<span class="separador">·</span><span>🖥️ Grade de vídeo: <a href="http://${status.ip_local}:${status.porta_video}/" target="_blank">http://${status.ip_local}:${status.porta_video}/</a></span>`
      : `<span class="separador">·</span><span>adicione uma câmera abaixo para iniciar</span>`}
    <span class="linha-secundaria">Abra esse endereço no celular ou na TV. Já esta tela de configuração só abre neste computador, por segurança.</span>
    ${status.porta_https ? `<span class="linha-secundaria">Para falar pela câmera usando o celular: <a href="https://${status.ip_local}:${status.porta_https}/" target="_blank">https://${status.ip_local}:${status.porta_https}/</a> (na primeira vez o navegador avisa que o certificado não é confiável: é o do próprio LocalCam, pode continuar).</span>` : ""}`;
  document.getElementById("linhaInicio").hidden = status.inicio_automatico === null;
  document.getElementById("inicio").checked = !!status.inicio_automatico;
}

function editar(c) {
  document.getElementById("tituloForm").textContent = "Editando: " + c.nome;
  document.getElementById("id").value = c.id;
  document.getElementById("tipo").value = c.tipo;
  mostrarCamposDoTipo();
  document.getElementById("canal").value = c.canal || 1;
  document.getElementById("senhaConta").value = "";
  document.getElementById("apagarConta").checked = false;
  document.getElementById("dicaConta").style.display = c.fala ? "inline" : "none";
  document.getElementById("linhaApagarConta").style.display = c.fala ? "flex" : "none";
  document.getElementById("nome").value = c.nome;
  document.getElementById("ip").value = c.ip;
  document.getElementById("usuario").value = c.usuario;
  document.getElementById("senha").value = "";
  document.getElementById("dicaSenha").style.display = "inline";
  document.getElementById("cancelar").style.display = "inline-block";
  window.scrollTo({ top: document.getElementById("form").offsetTop - 20, behavior: "smooth" });
}

document.getElementById("cancelar").onclick = () => {
  document.getElementById("form").reset();
  document.getElementById("id").value = "";
  document.getElementById("tituloForm").textContent = "Adicionar câmera";
  document.getElementById("dicaSenha").style.display = "none";
  document.getElementById("cancelar").style.display = "none";
  document.getElementById("dicaConta").style.display = "none";
  document.getElementById("linhaApagarConta").style.display = "none";
  mostrarCamposDoTipo();
};

async function remover(id, nome) {
  if (!confirm(`Remover "${nome}"?`)) return;
  await fetch("/api/cameras/" + id, { method: "DELETE" });
  carregarTudo();
}

document.getElementById("form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const corpo = {
    id: document.getElementById("id").value || null,
    tipo: document.getElementById("tipo").value,
    canal: parseInt(document.getElementById("canal").value || "1", 10),
    nome: document.getElementById("nome").value.trim(),
    ip: document.getElementById("ip").value.trim(),
    usuario: document.getElementById("usuario").value.trim(),
    senha: document.getElementById("senha").value,
    senha_conta: document.getElementById("senhaConta").value,
    apagar_conta: document.getElementById("apagarConta").checked,
  };
  const msg = document.getElementById("msg");
  if (!corpo.nome || !corpo.ip || !corpo.usuario) {
    msg.innerHTML = '<span class="erro">Preencha nome, IP e usuário.</span>';
    return;
  }
  if (!corpo.id && !corpo.senha) {
    msg.innerHTML = '<span class="erro">Informe a senha para uma câmera nova.</span>';
    return;
  }
  msg.textContent = "Salvando e reiniciando o go2rtc...";
  const r = await fetch("/api/cameras", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(corpo) });
  if (r.ok) {
    msg.innerHTML = '<span class="ok">Salvo!</span>';
    document.getElementById("cancelar").onclick();
    carregarTudo();
  } else {
    msg.innerHTML = '<span class="erro"></span>';
    msg.firstChild.textContent = await r.text();
  }
});

document.getElementById("inicio").addEventListener("change", async (e) => {
  await fetch("/api/inicio", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ativo: e.target.checked }) });
  carregarTudo();
});

carregarTudo();
setInterval(carregarTudo, 5000);
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------
# Servidor HTTP
# --------------------------------------------------------------------------

def _nome_do_host(valor):
    """'192.168.1.5:8766' -> '192.168.1.5'. Só aceita IP ou localhost: um site da internet que
    aponte o próprio domínio para o seu PC (DNS rebinding) é barrado aqui."""
    nome = urlsplit("//" + (valor or "")).hostname or ""
    if nome == "localhost":
        return nome
    try:
        ipaddress.ip_address(nome)
        return nome
    except ValueError:
        return None


class Handler(BaseHTTPRequestHandler):
    timeout = 20

    def log_message(self, fmt, *args):
        pass  # silencioso

    def _responder(self, corpo, codigo, tipo):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        if self._origem_grade:
            self.send_header("Access-Control-Allow-Origin", self._origem_grade)
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Vary", "Origin")
        self.end_headers()
        self.wfile.write(corpo)

    def _json(self, obj, codigo=200):
        self._responder(json.dumps(obj, ensure_ascii=False).encode("utf-8"), codigo,
                        "application/json; charset=utf-8")

    def _texto(self, texto, codigo=200, tipo="text/plain; charset=utf-8"):
        self._responder(texto.encode("utf-8"), codigo, tipo)

    def _liberado(self):
        """Decide quem pode pedir o quê. /api/grade e /api/ptz servem à grade de vídeo (celular,
        TV); todo o resto é configuração e só responde a este computador."""
        self._origem_grade = None
        host = _nome_do_host(self.headers.get("Host"))
        origem = self.headers.get("Origin")
        publico = urlsplit(self.path).path in ("/api/grade", "/api/ptz")
        if host and origem:
            if publico and origem == f"http://{host}:{PORTA_VIDEO}":
                self._origem_grade = origem
            elif origem != f"http://{host}:{PORTA_CONFIG}":
                host = None
        if not host:
            self._texto("Acesso negado", 403)
            return False
        if not publico and self.client_address[0] not in ("127.0.0.1", ip_local()):
            self._texto("A configuração só abre no computador onde o LocalCam está instalado.", 403)
            return False
        return True

    def _corpo_json(self):
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            raise ValueError("formato inválido")
        tamanho = int(self.headers.get("Content-Length", 0))
        if not 0 < tamanho <= 65536:
            raise ValueError("tamanho inválido")
        return json.loads(self.rfile.read(tamanho))

    def do_OPTIONS(self):
        if self._liberado():
            self._texto("")

    def do_GET(self):
        if not self._liberado():
            return
        url = urlsplit(self.path)
        if url.path in ("/", "/index.html"):
            self._texto(PAGINA, tipo="text/html; charset=utf-8")
        elif url.path == "/api/grade":
            self._json({"cameras": estado_das_cameras(),
                        "neste_pc": self.client_address[0] in ("127.0.0.1", ip_local()),
                        "porta_https": PORTA_HTTPS if _https_ligado else None})
        elif url.path == "/api/ptz":
            try:
                cid = parse_qs(url.query).get("id", [""])[0]
                self._json({"posicoes": camera_onvif(cid).posicoes()})
            except onvif.ErroOnvif as e:
                self._json({"erro": str(e)}, 502)
        elif url.path == "/api/cameras":
            contas = senhas_conta_do_yaml()
            self._json([dict(c, fala=c["id"] in contas) for c in carregar_cameras()])
        elif url.path == "/api/status":
            self._json({
                "go2rtc_rodando": bool(_go2rtc_proc and _go2rtc_proc.poll() is None),
                "ip_local": ip_local(),
                "porta_video": PORTA_VIDEO,
                "porta_https": PORTA_HTTPS if _https_ligado else None,
                "inicio_automatico": inicio_automatico(),
            })
        else:
            self._texto("Não encontrado", 404)

    def do_POST(self):
        if not self._liberado():
            return
        try:
            dados = self._corpo_json()
            if self.path == "/api/ptz":
                self._json({"ok": True, "posicoes": comando_ptz(dados)})
            elif self.path == "/api/cameras":
                erro = validar(dados)
                if erro:
                    self._texto(erro, 400)
                    return
                with _lock_dados:
                    self._salvar_camera(dados)
                self._json({"ok": True})
            elif self.path == "/api/ordem":
                with _lock_dados:
                    cams = carregar_cameras()
                    por_id = {c["id"]: c for c in cams}
                    ordenadas = [por_id[cid] for cid in dados if cid in por_id]
                    # qualquer câmera que não veio na lista (não deveria acontecer) fica no fim
                    ordenadas += [c for c in cams if c["id"] not in dados]
                    salvar_cameras(ordenadas)
                    gerar_viewer(ordenadas)  # só reordena a tela, não mexe no go2rtc
                self._json({"ok": True})
            elif self.path == "/api/inicio" and inicio_automatico() is not None:
                definir_inicio_automatico(bool(dados.get("ativo")))
                self._json({"ok": True})
            else:
                self._texto("Não encontrado", 404)
        except onvif.ErroOnvif as e:
            self._json({"erro": str(e)}, 502)
        except (ValueError, KeyError, TypeError, AttributeError):
            self._json({"erro": "pedido inválido"}, 400)

    def _salvar_camera(self, dados):
        cams = carregar_cameras()
        cid = dados.get("id") or proximo_id(cams, dados["tipo"], dados.get("canal"))
        nova = {
            "id": cid,
            "tipo": dados["tipo"],
            "nome": dados["nome"].strip(),
            "ip": dados["ip"],
            "usuario": dados["usuario"].strip(),
        }
        if dados["tipo"] == "dvr":
            nova["canal"] = dados["canal"]
        indice = next((i for i, c in enumerate(cams) if c["id"] == cid), None)
        if indice is not None:
            antiga = cams[indice]
            if antiga.get("mac") and antiga["ip"] == nova["ip"]:
                nova["mac"] = antiga["mac"]  # IP trocado à mão: o MAC é aprendido de novo
            cams[indice] = nova  # edição: mantém a posição na ordem
        else:
            cams.append(nova)  # nova câmera: vai pro fim da lista
        salvar_cameras(cams)  # antes de aplicar: o go2rtc só sobe se houver câmera gravada
        extra = {}
        if dados.get("senha"):
            extra["_senha_nova"] = dados["senha"]
        if dados.get("senha_conta"):
            extra["_senha_conta"] = str(dados["senha_conta"])
        if dados.get("apagar_conta"):
            extra["_sem_conta"] = True
        cams = [dict(c, **extra) if c["id"] == cid else c for c in cams]
        aplicar(cams)

    def do_DELETE(self):
        if not self._liberado():
            return
        m = re.match(r"^/api/cameras/(\w+)$", self.path)
        if m:
            with _lock_dados:
                cams = [c for c in carregar_cameras() if c["id"] != m.group(1)]
                salvar_cameras(cams)
                aplicar(cams)
            self._json({"ok": True})
        else:
            self._texto("Não encontrado", 404)


class Ponte(Handler):
    """Atende a grade de vídeo na rede (1984, e 8443 em HTTPS): responde /api/grade e /api/ptz e
    repassa o resto ao go2rtc, que escuta só neste computador."""
    https = False
    _LOCAIS = ("/api/grade", "/api/ptz")

    def setup(self):
        if self.https:  # o aperto de mão TLS acontece aqui, fora da fila de conexões
            self.request.settimeout(self.timeout)
            self.request.do_handshake()
        super().setup()

    def _liberado(self):
        self._origem_grade = None
        host = self.headers.get("Host") or ""
        origem = self.headers.get("Origin")
        esquema = "https" if self.https else "http"
        if not _nome_do_host(host) or (origem and origem != f"{esquema}://{host}"):
            self._texto("Acesso negado", 403)
            return False
        return True

    def do_GET(self):
        if not self._liberado():
            return
        if urlsplit(self.path).path in self._LOCAIS:
            super().do_GET()
        else:
            self._repassar()

    do_HEAD = do_GET

    def do_POST(self):
        if urlsplit(self.path).path == "/api/ptz":
            super().do_POST()
        elif self._liberado():
            self._texto("Não encontrado", 404)

    def do_OPTIONS(self):
        if self._liberado():
            self._texto("Não encontrado", 404)

    do_DELETE = do_OPTIONS

    def _repassar(self):
        try:
            alvo = socket.create_connection(("127.0.0.1", PORTA_GO2RTC), timeout=5)
        except OSError:
            self._texto("O vídeo ainda está iniciando. Tente de novo em alguns segundos.", 503)
            return
        websocket = "websocket" in (self.headers.get("Upgrade") or "").lower()
        cabecalho = [self.requestline]
        cabecalho += [f"{k}: {v}" for k, v in self.headers.items()
                      if k.lower() not in ("content-length", "transfer-encoding")
                      and (websocket or k.lower() not in ("connection", "keep-alive"))]
        if not websocket:
            cabecalho.append("Connection: close")
        alvo.sendall(("\r\n".join(cabecalho) + "\r\n\r\n").encode("latin-1"))
        self.close_connection = True
        if websocket:  # conversa longa nos dois sentidos, pode ficar quieta por muito tempo
            alvo.settimeout(None)
            self.connection.settimeout(None)

            def ida():
                try:
                    while dados := self.rfile.read1(65536):
                        alvo.sendall(dados)
                except OSError:
                    pass
                finally:
                    try:
                        alvo.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
            threading.Thread(target=ida, daemon=True).start()
        else:
            alvo.settimeout(30)
        try:
            while dados := alvo.recv(65536):
                self.wfile.write(dados)
        except OSError:
            pass
        finally:
            alvo.close()


class PonteSegura(Ponte):
    https = True


_https_ligado = False


class Servidor(ThreadingHTTPServer):
    daemon_threads = True
    # No Windows, reaproveitar endereço deixaria duas cópias do programa abrirem a mesma porta
    allow_reuse_address = platform.system() != "Windows"

    def handle_error(self, request, client_address):
        erro = sys.exc_info()[1]
        if not isinstance(erro, (OSError, ssl.SSLError)):  # cliente que desistiu não é erro
            super().handle_error(request, client_address)


def subir(servidor):
    threading.Thread(target=servidor.serve_forever, daemon=True).start()


def abrir_navegador():
    porta = PORTA_VIDEO if carregar_cameras() else PORTA_CONFIG
    for _ in range(40):  # só abre quando a página já responde
        if testar_porta("127.0.0.1", porta, 0.5):
            break
        time.sleep(0.25)
    webbrowser.open(f"http://localhost:{porta}/")


def main():
    global _https_ligado
    segundo_plano = "--segundo-plano" in sys.argv
    try:
        servidor = Servidor(("0.0.0.0", PORTA_CONFIG), Handler)
    except OSError:
        print(f"O LocalCam já está rodando (ou outro programa usa a porta {PORTA_CONFIG}).")
        if not segundo_plano:
            abrir_navegador()
        return
    try:
        subir(Servidor(("0.0.0.0", PORTA_VIDEO), Ponte))  # só IPv4, de propósito
    except OSError as e:
        print(f"Porta {PORTA_VIDEO} ocupada, a grade de vídeo não vai abrir: {e}")
    if garantir_certificado():
        try:
            seguro = Servidor(("0.0.0.0", PORTA_HTTPS), PonteSegura)
            contexto = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            contexto.load_cert_chain(CERT_PATH, CHAVE_PATH)
            seguro.socket = contexto.wrap_socket(seguro.socket, server_side=True,
                                                 do_handshake_on_connect=False)
            subir(seguro)
            _https_ligado = True
        except (OSError, ssl.SSLError) as e:
            print(f"HTTPS indisponível: {e}")
    garantir_go2rtc()
    cams_salvas = carregar_cameras()
    if cams_salvas:
        aplicar(cams_salvas)  # regera cameras.generated.js + go2rtc.yaml e sobe o go2rtc
    threading.Thread(target=vigiar_go2rtc, daemon=True).start()
    print("")
    print("=== LocalCam ===")
    print(f"Ver as câmeras:  http://localhost:{PORTA_VIDEO}/")
    print(f"No celular e TV: http://{ip_local()}:{PORTA_VIDEO}/")
    if _https_ligado:
        print(f"Para falar pelo celular: https://{ip_local()}:{PORTA_HTTPS}/")
    print(f"Configurar:      http://localhost:{PORTA_CONFIG}/ (só neste computador)")
    print("Ctrl+C para encerrar (derruba o go2rtc junto).")
    print("")
    if not segundo_plano:
        threading.Thread(target=abrir_navegador, daemon=True).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        parar_go2rtc()


if __name__ == "__main__":
    main()
