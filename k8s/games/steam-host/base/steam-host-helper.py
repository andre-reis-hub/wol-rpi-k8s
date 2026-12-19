#!/usr/bin/env python3
"""steam-host-helper: roda no container (supervisor, usuario "default").

1. Vigia do Big Picture. Quando o Steam Link conecta com um jogo ja aberto, o
   Big Picture abre POR CIMA e fica preso na tela "iniciando jogo" (fundo preto,
   logo girando, "ABORT GAME"), so com o som do jogo. Se o Big Picture esta na
   frente com essa tela e existe janela de jogo, minimiza o Big Picture e ativa
   o jogo. Outras telas do Big Picture (biblioteca, loja...) nao sao tocadas.

2. Steam que nao abriu. A imagem reinicia o Xorg uma vez quando os controles
   virtuais do Sunshine aparecem (start-dumb-udev.sh). Se isso cai depois de a
   Steam comecar a abrir (visto em 14/12 e 18/12, ~18 s apos o start), ela morre
   junto e o autostart nao roda de novo: pod Ready, sem Steam. So nos primeiros
   minutos do pod, com a Steam ausente por 60 s e o X de pe, abre a Steam com o
   mesmo comando do autostart (no maximo 2 vezes). Depois disso nao mexe: fechar
   a Steam de proposito continua valendo.

3. QR de login. Se a Steam esta pedindo login, serve SO a janela de login (com
   o QR) para o painel do RPi. Sem login pendente, /login.png da 404: a tela
   da sessao logada nunca sai daqui.

HTTP so com token (header X-Token = env STEAM_HELPER_TOKEN; sem token o servidor
nem sobe) e so no IP da LAN (STEAM_HOST_LAN_IP). Nunca expor no cloudflared.
"""
import hmac
import http.server
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time

DISPLAY = os.environ.get('DISPLAY', ':55')
PORT = int(os.environ.get('STEAM_HELPER_PORT', '8084'))
BIND = os.environ.get('STEAM_HOST_LAN_IP', '192.168.15.14')
TOKEN = os.environ.get('STEAM_HELPER_TOKEN', '')
INTERVALO = 2

BP_TITULO = 'Steam Big Picture Mode'
# Titulos da janela de login do cliente Steam (EN/PT)
LOGIN_RE = re.compile(r'^(Sign in to Steam|Steam Sign In|Iniciar sess|Entrar na Steam)', re.I)
# Tela "iniciando jogo" do Big Picture: quase tudo preto puro
PRETO_LIMIAR = 12        # 0-255 em cinza
PRETO_FRACAO = 0.90
# Steam que nao abriu (item 2)
GARANTE_JANELA = 600     # s desde o start do helper (= do pod) em que ainda age
GARANTE_AUSENTE = 60     # s seguidos sem processo da Steam antes de abrir
GARANTE_TENTATIVAS = 2
STEAM_COMMS = ('steam', 'steam.sh', 'steamwebhelper')
AUTOSTART = os.path.expanduser('~/.config/autostart/Steam.desktop')


def log(msg):
    print(time.strftime('%H:%M:%S'), msg, flush=True)


def run(*cmd, timeout=5):
    env = dict(os.environ, DISPLAY=DISPLAY)
    return subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)


def janelas():
    """[(id_int, pid, titulo)] via wmctrl -lp."""
    try:
        out = run('wmctrl', '-lp').stdout.decode(errors='replace')
    except Exception:
        return []
    res = []
    for linha in out.splitlines():
        p = linha.split(None, 4)
        if len(p) < 4:
            continue
        try:
            wid = int(p[0], 16)
        except ValueError:
            continue
        pid = int(p[2]) if p[2].isdigit() else 0
        res.append((wid, pid, p[4] if len(p) > 4 else ''))
    return res


def app_id(pid):
    """AppId do jogo (env SteamGameId/SteamAppId do processo) ou 0."""
    try:
        with open(f'/proc/{pid}/environ', 'rb') as f:
            env = f.read().split(b'\0')
    except OSError:
        return 0
    for item in env:
        for chave in (b'SteamGameId=', b'SteamAppId='):
            if item.startswith(chave):
                try:
                    v = int(item[len(chave):])
                except ValueError:
                    continue
                if v > 0:
                    return v
    return 0


def janela_ativa():
    try:
        return int(run('xdotool', 'getactivewindow').stdout.strip() or 0)
    except Exception:
        return 0


def jogo_e_bp(js):
    jogo = bp = None
    for wid, pid, titulo in js:
        if titulo == BP_TITULO:
            bp = wid
        elif pid and app_id(pid):
            jogo = (wid, titulo)
    return jogo, bp


def tela_preta(wid):
    """Fracao de pixels quase pretos da janela (reduzida para 64x36)."""
    r = run('import', '-silent', '-window', str(wid), '-resize', '64x36!',
            '-colorspace', 'Gray', '-depth', '8', 'gray:-', timeout=10)
    dados = r.stdout
    if r.returncode != 0 or not dados:
        return 0.0
    return sum(1 for b in dados if b < PRETO_LIMIAR) / len(dados)


def vigia():
    ultimo = 0.0
    seguidas = 0  # 2 leituras seguidas: ignora tela preta passageira de carregamento
    while True:
        time.sleep(INTERVALO)
        try:
            js = janelas()
            jogo, bp = jogo_e_bp(js)
            if not jogo or not bp or janela_ativa() != bp:
                seguidas = 0
                continue
            fracao = tela_preta(bp)
            if fracao < PRETO_FRACAO:
                seguidas = 0
                continue  # Big Picture aberto de proposito (biblioteca etc.)
            seguidas += 1
            if seguidas < 2:
                continue
            seguidas = 0
            run('xdotool', 'windowminimize', str(bp))
            time.sleep(0.5)
            run('xdotool', 'windowactivate', str(jogo[0]))
            agora = time.time()
            log(f'Big Picture cobrindo o jogo ({fracao:.0%} preto): '
                f'jogo "{jogo[1]}" trazido para frente'
                + (' (de novo em <30s)' if agora - ultimo < 30 else ''))
            ultimo = agora
            time.sleep(3)
        except Exception as e:
            log(f'vigia: erro {e!r}')
            time.sleep(10)


def steam_aberta():
    """Cliente Steam de pe: o steamwebhelper desenha a janela de login e a
    principal. Sem ele a Steam ainda esta baixando/atualizando (host novo)."""
    for p in os.listdir('/proc'):
        if not p.isdigit():
            continue
        try:
            with open(f'/proc/{p}/comm') as f:
                if f.read().strip() == 'steamwebhelper':
                    return True
        except OSError:
            continue
    return False


def steam_rodando():
    """Qualquer processo da Steam (inclui o bootstrap baixando/atualizando,
    que ainda nao tem steamwebhelper)."""
    for p in os.listdir('/proc'):
        if not p.isdigit():
            continue
        try:
            with open(f'/proc/{p}/comm') as f:
                if f.read().strip() in STEAM_COMMS:
                    return True
        except OSError:
            continue
    return False


def comando_steam():
    """Mesmo comando do autostart que a imagem grava a cada boot (com o
    STEAM_ARGS do overlay); sem o arquivo, /usr/games/steam + STEAM_ARGS."""
    try:
        with open(AUTOSTART) as f:
            for linha in f:
                if linha.startswith('Exec='):
                    return [a for a in shlex.split(linha[5:].strip()) if not a.startswith('%')]
    except OSError:
        pass
    return ['/usr/games/steam'] + shlex.split(os.environ.get('STEAM_ARGS', ''))


def garante_steam():
    inicio = time.monotonic()
    ausente, tentativas = 0, 0
    while time.monotonic() - inicio < GARANTE_JANELA and tentativas < GARANTE_TENTATIVAS:
        time.sleep(5)
        try:
            if steam_rodando():
                ausente = 0
                continue
            ausente += 5
            if ausente < GARANTE_AUSENTE or run('xdotool', 'getdisplaygeometry').returncode != 0:
                continue
            cmd = comando_steam()
            logf = open(os.path.expanduser('~/.cache/log/steam-helper-start.log'), 'ab')
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf,
                             env=dict(os.environ, DISPLAY=DISPLAY), start_new_session=True,
                             cwd=os.path.expanduser('~'))
            tentativas += 1
            ausente = 0
            log(f'Steam nao estava aberta ha {GARANTE_AUSENTE}s (Xorg reiniciado no meio do start?): '
                f'aberta de novo ({tentativas}/{GARANTE_TENTATIVAS}): {" ".join(cmd)}')
        except Exception as e:
            log(f'garante_steam: erro {e!r}')
    log('garante_steam: fim da janela de start')


def janela_login():
    for wid, pid, titulo in janelas():
        if LOGIN_RE.match(titulo) and not app_id(pid):
            return wid, titulo
    return None


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'steam-host-helper'
    sys_version = ''

    def log_message(self, fmt, *args):
        pass  # o painel consulta a cada 30s; nao poluir o log

    def _ok_token(self):
        recebido = self.headers.get('X-Token', '')
        return bool(TOKEN) and hmac.compare_digest(recebido.encode(), TOKEN.encode())

    def _responde(self, codigo, corpo=b'', tipo='application/json'):
        self.send_response(codigo)
        self.send_header('Content-Type', tipo)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def do_GET(self):
        if not self._ok_token():
            return self._responde(403, b'{"erro":"token"}')
        if self.path == '/status':
            js = janelas()
            jogo, bp = jogo_e_bp(js)
            login = janela_login()
            corpo = {
                'steam': steam_aberta(),
                'login': bool(login),
                'login_titulo': login[1] if login else None,
                'jogo': jogo[1] if jogo else None,
                'bp_na_frente': bool(bp) and janela_ativa() == bp,
            }
            return self._responde(200, json.dumps(corpo).encode())
        if self.path.startswith('/login.png'):
            login = janela_login()
            if not login:
                return self._responde(404, b'{"erro":"sem login pendente"}')
            r = run('import', '-silent', '-window', str(login[0]), 'png:-', timeout=10)
            if r.returncode != 0 or not r.stdout:
                return self._responde(500, b'{"erro":"captura"}')
            return self._responde(200, r.stdout, 'image/png')
        return self._responde(404, b'{"erro":"rota"}')


def main():
    threading.Thread(target=vigia, daemon=True).start()
    threading.Thread(target=garante_steam, daemon=True).start()
    log('vigia do Big Picture ativo')
    if not TOKEN:
        log('STEAM_HELPER_TOKEN vazio: HTTP (QR de login) desligado')
        while True:
            time.sleep(3600)
    srv = http.server.ThreadingHTTPServer((BIND, PORT), Handler)
    log(f'HTTP em {BIND}:{PORT} (status e QR de login, com token)')
    srv.serve_forever()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
