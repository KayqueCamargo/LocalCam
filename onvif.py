"""Cliente ONVIF mínimo (só biblioteca padrão): mover a câmera e usar posições salvas.

Usa o mesmo usuário/senha da "Conta da câmera" já cadastrada para o vídeo. O login vai
como resumo (PasswordDigest), então a senha nunca trafega em texto aberto.
"""
import base64
import datetime
import hashlib
import os
import re
import urllib.error
import urllib.request
from xml.sax.saxutils import escape, unescape

PORTA = 2020  # porta ONVIF das câmeras Tapo

_WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
_DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"
_PTZ = 'xmlns="http://www.onvif.org/ver20/ptz/wsdl"'
_TT = 'xmlns="http://www.onvif.org/ver10/schema"'
_PERFIL = "<ProfileToken>profile_1</ProfileToken>"


class ErroOnvif(Exception):
    pass


# sem proxy: a conversa é sempre direta com a câmera, dentro da rede local
_abridor = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Camera:
    def __init__(self, ip, usuario, senha):
        self.ip, self.usuario, self.senha = ip, usuario, senha

    def _chamar(self, corpo):
        nonce = os.urandom(16)
        criado = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        resumo = base64.b64encode(
            hashlib.sha1(nonce + criado.encode() + self.senha.encode()).digest()
        ).decode()
        envelope = (
            '<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Header>'
            f'<Security xmlns="{_WSSE}"><UsernameToken><Username>{escape(self.usuario)}</Username>'
            f'<Password Type="{_DIGEST}">{resumo}</Password>'
            f"<Nonce>{base64.b64encode(nonce).decode()}</Nonce>"
            f'<Created xmlns="{_WSU}">{criado}</Created></UsernameToken></Security>'
            f"</s:Header><s:Body>{corpo}</s:Body></s:Envelope>"
        )
        req = urllib.request.Request(
            f"http://{self.ip}:{PORTA}/onvif/service",
            envelope.encode("utf-8"),
            {"Content-Type": "application/soap+xml; charset=utf-8"},
        )
        try:
            with _abridor.open(req, timeout=5) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise ErroOnvif(f"a câmera recusou o comando (HTTP {e.code})") from None
        except OSError:
            raise ErroOnvif("a câmera não respondeu") from None

    def mover(self, x, y):
        """Começa a mover. x: -1 esquerda a 1 direita; y: -1 baixo a 1 cima."""
        self._chamar(f"<ContinuousMove {_PTZ}>{_PERFIL}<Velocity>"
                     f'<PanTilt {_TT} x="{x:.2f}" y="{y:.2f}"/></Velocity></ContinuousMove>')

    def parar(self):
        self._chamar(f"<Stop {_PTZ}>{_PERFIL}<PanTilt>true</PanTilt><Zoom>false</Zoom></Stop>")

    def posicoes(self):
        xml = self._chamar(f"<GetPresets {_PTZ}>{_PERFIL}</GetPresets>")
        achados = re.findall(
            r'<(?:\w+:)?Preset\b[^>]*\btoken="([^"]+)"[^>]*>(.*?)</(?:\w+:)?Preset>', xml, re.S)
        saida = []
        for token, miolo in achados:
            nome = re.search(r"<(?:\w+:)?Name>([^<]*)<", miolo)
            saida.append({"token": token, "nome": unescape(nome.group(1)) if nome else token})
        return saida

    def salvar_posicao(self, nome):
        self._chamar(f"<SetPreset {_PTZ}>{_PERFIL}<PresetName>{escape(nome)}</PresetName></SetPreset>")

    def ir_para(self, token):
        self._chamar(f"<GotoPreset {_PTZ}>{_PERFIL}<PresetToken>{escape(token)}</PresetToken></GotoPreset>")

    def apagar_posicao(self, token):
        self._chamar(f"<RemovePreset {_PTZ}>{_PERFIL}<PresetToken>{escape(token)}</PresetToken></RemovePreset>")
