import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta
from functools import wraps

import requests
import urllib3
import wakeonlan
from dotenv import load_dotenv
from flask import Flask, redirect, render_template, request, session, url_for

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ['SECRET_KEY']

USERNAME = os.environ['USERNAME']
PASSWORD = os.environ['PASSWORD']
GUEST_USERNAME = os.environ.get('GUEST_USERNAME', '')
GUEST_PASSWORD = os.environ.get('GUEST_PASSWORD', '')

PC_MAC = os.environ['PC_MAC']
PC_LOCAL_IP = os.environ['PC_LOCAL_IP']
REGISTER_TOKEN = os.environ.get('REGISTER_TOKEN', '')
PC_SSH_USER = os.environ.get('PC_SSH_USER', 'andre-reis')

PUBLIC_HOST = os.environ.get('PUBLIC_HOST', PC_LOCAL_IP)
# Se AUTO_PUBLIC_IP=true, descobre o IP publico real automaticamente
AUTO_PUBLIC_IP = os.environ.get('AUTO_PUBLIC_IP', 'true').lower() == 'true'
_public_ip_cache = {'ip': None, 'ts': 0}
PUBLIC_IP_TTL = 300  # segundos (5 min) - evita consultar toda hora


def get_public_host():
    """Retorna o IP publico real. Descobre via servico externo (com cache de
    5 min) se AUTO_PUBLIC_IP=true; senao usa PUBLIC_HOST do .env."""
    import time as _t
    if not AUTO_PUBLIC_IP:
        return PUBLIC_HOST
    agora = _t.time()
    if _public_ip_cache['ip'] and (agora - _public_ip_cache['ts']) < PUBLIC_IP_TTL:
        return _public_ip_cache['ip']
    for url in ('https://api.ipify.org', 'https://ifconfig.me/ip', 'https://icanhazip.com'):
        try:
            r = requests.get(url, timeout=3)
            if r.status_code == 200:
                ip = r.text.strip()
                if ip:
                    _public_ip_cache['ip'] = ip
                    _public_ip_cache['ts'] = agora
                    return ip
        except Exception:
            continue
    # fallback: cache antigo ou PUBLIC_HOST
    return _public_ip_cache['ip'] or PUBLIC_HOST

K8S_API = os.environ.get('K8S_API', 'https://192.168.15.14:6443')
K8S_TOKEN = os.environ.get('K8S_TOKEN', '')
K8S_CA_CERT = os.environ.get('K8S_CA_CERT', '')

PALWORLD_API_URL = os.environ.get('PALWORLD_API_URL', '')
PALWORLD_API_USER = os.environ.get('PALWORLD_API_USER', 'admin')
PALWORLD_API_PASS = os.environ.get('PALWORLD_API_PASS', '')

LOKI_URL = os.environ.get('LOKI_URL', 'http://192.168.15.14:31100')
LOKI_WINDOW_HOURS = int(os.environ.get('LOKI_WINDOW_HOURS', '12'))
# Host Steam: eventos do sidecar steam-logs do pod atual (o pod vive dias com o
# jogo aberto; filtrar pelo pod ja zera tudo quando ele e recriado)
STEAM_LOKI_WINDOW_HOURS = int(os.environ.get('STEAM_LOKI_WINDOW_HOURS', '168'))
CHAT_LIMIT = int(os.environ.get('CHAT_LIMIT', '10'))

WAKING_TIMEOUT = 300
SHUTDOWN_TIMEOUT = 90
# Botao "Jogar" (tipo stream): WoL + boot + kubelet + agendamento do pod
PLAY_TIMEOUT = 900
STATE_FILE = os.path.join(os.path.dirname(__file__), 'state.json')

GAMES = {
    'palworld': {
        'nome': 'Palworld',
        'emoji': '🎮',
        'namespace': 'palworld',
        'deployment': 'palworld-server',
        'porta_conexao': 30211,
        'fonte_players': 'rest',
        'log_join': 'joined the server',
        'log_leave': 'left the server',
        'log_name_regex': r'(\w[\w .-]*) joined the server',
        'log_leave_name_regex': r'(\w[\w .-]*) left the server',
        'chat_filtro': r'\\[CHAT\\] <',
        'chat_regex': r'\[CHAT\]\s+<([^>]+)>\s+(.+)$',
    },
    'abiotic-factor': {
        'nome': 'Abiotic Factor',
        'emoji': '🧪',
        'namespace': 'abiotic-factor',
        'deployment': 'abiotic-factor-server',
        'porta_conexao': 7777,
        'so_ip': True,  # porta padrao (7777) -> no jogo basta o IP, copia so o IP
        'fonte_players': 'loki',
        'log_join': 'entered the facility',
        'log_leave': 'exited the facility',
        'log_name_regex': r'CHAT LOG:\s+(.+?) has entered the facility',
        'log_leave_name_regex': r'CHAT LOG:\s+(.+?) has exited the facility',
        'chat_filtro': 'CHAT LOG:',
        'chat_regex': r'CHAT LOG:\s+(\S+)\s+(.+)$',
    },
    'valheim': {
        'nome': 'Valheim',
        'emoji': '🛡️',
        'namespace': 'valheim',
        'deployment': 'valheim-server',
        'porta_conexao': 30456,
        'fonte_players': 'loki_valheim',
        'chat_filtro': None,
        'chat_regex': None,
    },
    'enshrouded': {
        'nome': 'Enshrouded',
        'emoji': '🌫️',
        'namespace': 'enshrouded',
        'deployment': 'enshrouded-server',
        'porta_conexao': 15637,
        'fonte_players': 'log_remote',
        'chat_filtro': None,
        'chat_regex': None,
    },
    # Steam headless + Sunshine (docs/steam-host.md). Nao e servidor dedicado:
    # e um PC de jogo em streaming. Conexao so na rede local (Moonlight) ou via
    # convite do Remote Play Together (relay da Valve) -> nada de porta publica.
    'steam-host-01': {
        'nome': 'Steam - Full Metal Furies',
        'emoji': '🎮',
        'namespace': 'steam-host-01',
        'deployment': 'steam-host',
        'tipo': 'stream',           # card mostra "como entrar" em vez de IP:porta
        'ip_local': '192.168.15.14',
        'porta_novnc': 8083,
        'porta_helper': 8084,       # steam-host-helper: status + QR de login
        'fonte_players': 'steam',  # sidecar steam-logs -> Loki (docs/steam-host.md)
        'chat_filtro': None,
        'chat_regex': None,
    },
    # Segunda conta Steam. Um host Steam por vez (mesma GPU e mesmas portas).
    'steam-host-02': {
        'nome': 'Steam - Conta 2',
        'emoji': '🕹️',
        'namespace': 'steam-host-02',
        'deployment': 'steam-host',
        'tipo': 'stream',
        'ip_local': '192.168.15.14',
        'porta_novnc': 8083,
        'porta_helper': 8084,
        'fonte_players': 'steam',  # sidecar steam-logs -> Loki (docs/steam-host.md)
        'chat_filtro': None,
        'chat_regex': None,
    },
}

# Jogos com save de mundo no fluxo de backup/restore/reset por jogo.
# O steam-host fica de fora: o save do jogo vai no Steam Cloud e a config
# tem backup proprio (Fase 5 do docs/steam-host.md).
GAMES_COM_SAVE = {k: v for k, v in GAMES.items() if v.get('tipo') != 'stream'}

# Padroes que NAO sao chat de jogador (filtrar para nao poluir)
ABIOTIC_NAO_CHAT = ('has entered the facility', 'has exited the facility')


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {'ip': None, 'services': [], 'last_seen': None, 'waking': False, 'waking_since': None,
            'shutting_down': False, 'shutting_down_since': None}

def save_state(state):
    with open(STATE_FILE, 'w') as f:
        json.dump(state, f)


# Agente, requisicoes e a thread de religar mexem no mesmo state.json
_state_lock = threading.RLock()


def update_state(**campos):
    """Le, altera so os campos dados (None remove) e grava, sob lock."""
    with _state_lock:
        state = load_state()
        for k, v in campos.items():
            if v is None:
                state.pop(k, None)
            else:
                state[k] = v
        save_state(state)
        return state


def gpu_falhou(state, online):
    """O agente do i9 achou Xid 79 ("fallen off the bus") no kernel deste boot."""
    return online and state.get('gpu_ok') is False


# ---- PC desligado com a GPU caida ----
# Com a GTX 1660 fora do barramento, o desligamento termina limpo (sync feito,
# journal encerrado) mas a placa-mae trava no corte de energia: cooler e LEDs
# ligados, sem resposta. Receita empirica: 2 WoL com ~1 min de intervalo fazem
# ele apagar de vez, e o 3o liga. O painel lembra disso (desligou_travado) e o
# "Ligar PC" manda WoL a cada RELIGAR_INTERVALO ate o PC responder ao ping.
RELIGAR_MAX = 4
RELIGAR_INTERVALO = 60
RELIGAR_ESPERA_FINAL = 180  # boot depois do ultimo WoL


def _religar_travado(inicio=1):
    for n in range(inicio, RELIGAR_MAX + 1):
        wakeonlan.send_magic_packet(PC_MAC)
        agora = datetime.utcnow().isoformat()
        update_state(waking=True, waking_since=agora,
                     religando={'enviados': n, 'since': agora})
        espera = RELIGAR_ESPERA_FINAL if n == RELIGAR_MAX else RELIGAR_INTERVALO
        for _ in range(espera // 5):
            time.sleep(5)
            if pc_online():
                update_state(religando=None, desligou_travado=None)
                return
    # Nao ligou: mantem desligou_travado (proximo "Ligar" repete a sequencia)
    update_state(religando=None)


def _religando_ativo(state):
    r = state.get('religando') or {}
    if not r.get('since'):
        return False
    elapsed = (datetime.utcnow() - datetime.fromisoformat(r['since'])).total_seconds()
    return elapsed < RELIGAR_ESPERA_FINAL + 30


def ligar_pc(forcar_travado=False):
    """WoL normal, ou a sequencia de varios WoL se o PC desligou travado."""
    with _state_lock:
        state = load_state()
        if _religando_ativo(state):
            return  # sequencia ja em andamento
        agora = datetime.utcnow().isoformat()
        if forcar_travado or state.get('desligou_travado'):
            state['desligou_travado'] = True
            state['religando'] = {'enviados': 0, 'since': agora}
            save_state(state)
            threading.Thread(target=_religar_travado, daemon=True).start()
            return
        wakeonlan.send_magic_packet(PC_MAC)
        state.update(waking=True, waking_since=agora,
                     shutting_down=False, shutting_down_since=None)
        save_state(state)


def is_waking(state):
    if not state.get('waking') or not state.get('waking_since'):
        return False
    elapsed = (datetime.utcnow() - datetime.fromisoformat(state['waking_since'])).total_seconds()
    return elapsed < WAKING_TIMEOUT

def is_shutting_down(state):
    if not state.get('shutting_down') or not state.get('shutting_down_since'):
        return False
    elapsed = (datetime.utcnow() - datetime.fromisoformat(state['shutting_down_since'])).total_seconds()
    return elapsed < SHUTDOWN_TIMEOUT

def pc_online():
    result = subprocess.run(['ping', '-c', '1', '-W', '1', PC_LOCAL_IP], capture_output=True)
    return result.returncode == 0


def _k8s_headers():
    return {'Authorization': f'Bearer {K8S_TOKEN}'}


def _k8s_verify():
    return K8S_CA_CERT if K8S_CA_CERT and os.path.exists(K8S_CA_CERT) else False


def get_game_replicas(game):
    g = GAMES[game]
    try:
        url = f"{K8S_API}/apis/apps/v1/namespaces/{g['namespace']}/deployments/{g['deployment']}"
        r = requests.get(url, headers=_k8s_headers(), verify=_k8s_verify(), timeout=4)
        if r.status_code == 200:
            return r.json().get('spec', {}).get('replicas', 0)
    except Exception:
        pass
    return None


def scale_game(game, replicas):
    g = GAMES[game]
    try:
        url = f"{K8S_API}/apis/apps/v1/namespaces/{g['namespace']}/deployments/{g['deployment']}/scale"
        headers = _k8s_headers()
        headers['Content-Type'] = 'application/merge-patch+json'
        body = json.dumps({'spec': {'replicas': replicas}})
        r = requests.patch(url, headers=headers, data=body, verify=_k8s_verify(), timeout=6)
        return r.status_code in (200, 201)
    except Exception:
        return False


def stream_estado(game):
    """'pronto' se ha pod Ready (desktop/Xorg de pe; o Steam abre uns segundos
    depois), 'gpu' se o kubelet esta recusando o pod porque a GPU caiu (Xid 79:
    so volta com reboot do PC), senao 'iniciando'."""
    g = GAMES[game]
    try:
        url = (f"{K8S_API}/api/v1/namespaces/{g['namespace']}/pods"
               f"?labelSelector=app%3D{g['deployment']}")
        r = requests.get(url, headers=_k8s_headers(), verify=_k8s_verify(), timeout=6)
        if r.status_code != 200:
            return 'iniciando'
        recusado = False
        for pod in r.json().get('items', []):
            if pod.get('metadata', {}).get('deletionTimestamp'):
                continue
            st = pod.get('status', {})
            for c in st.get('conditions', []):
                if c.get('type') == 'Ready' and c.get('status') == 'True':
                    return 'pronto'
            if (st.get('reason') == 'UnexpectedAdmissionError'
                    and 'GPU' in (st.get('message') or '')):
                recusado = True
        return 'gpu' if recusado else 'iniciando'
    except Exception:
        return 'iniciando'


STEAM_HELPER_TOKEN = os.environ.get('STEAM_HELPER_TOKEN', '')


def helper_get(game, caminho, timeout=3):
    """GET no steam-host-helper do pod (so LAN, com token). None se falhar."""
    g = GAMES[game]
    if not STEAM_HELPER_TOKEN or not g.get('porta_helper'):
        return None
    try:
        r = requests.get(f"http://{g['ip_local']}:{g['porta_helper']}{caminho}",
                         headers={'X-Token': STEAM_HELPER_TOKEN}, timeout=timeout)
        return r if r.status_code == 200 else None
    except Exception:
        return None


def outro_stream_ligado(game):
    """Nome de outro host Steam ligado (ou None). Hosts Steam usam a mesma GPU
    e as mesmas portas (hostNetwork): so um por vez."""
    for outro, g in GAMES.items():
        if outro != game and g.get('tipo') == 'stream' and get_game_replicas(outro):
            return g['nome']
    return None


def play_pendente(state, game):
    """Clicaram Jogar com o PC desligado: escalar o pod assim que o PC subir."""
    p = state.get('play_pending') or {}
    if p.get('game') != game or not p.get('since'):
        return False
    elapsed = (datetime.utcnow() - datetime.fromisoformat(p['since'])).total_seconds()
    return elapsed < PLAY_TIMEOUT


def get_palworld_metrics():
    if not PALWORLD_API_URL:
        return None
    try:
        resp = requests.get(f'{PALWORLD_API_URL}/v1/api/metrics',
                            auth=(PALWORLD_API_USER, PALWORLD_API_PASS), timeout=3)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None


def get_palworld_players():
    if not PALWORLD_API_URL:
        return []
    try:
        resp = requests.get(f'{PALWORLD_API_URL}/v1/api/players',
                            auth=(PALWORLD_API_USER, PALWORLD_API_PASS), timeout=3)
        if resp.status_code == 200:
            return [p.get('name', '?') for p in resp.json().get('players', [])]
    except Exception:
        pass
    return []


def _loki_query_range(logql, hours, direction='forward', limit=2000):
    try:
        end = datetime.utcnow()
        start = end - timedelta(hours=hours)
        params = {'query': logql, 'start': str(int(start.timestamp() * 1e9)),
                  'end': str(int(end.timestamp() * 1e9)), 'limit': str(limit), 'direction': direction}
        r = requests.get(f'{LOKI_URL}/loki/api/v1/query_range', params=params, timeout=5)
        if r.status_code == 200:
            return r.json().get('data', {}).get('result', [])
    except Exception:
        pass
    return None


def get_loki_players(game):
    g = GAMES[game]
    ns = g['namespace']
    logql = f'{{namespace="{ns}"}} |~ "{g["log_join"]}|{g["log_leave"]}"'
    result = _loki_query_range(logql, LOKI_WINDOW_HOURS)
    if result is None:
        return None
    eventos = []
    re_join = re.compile(g['log_name_regex'])
    re_leave = re.compile(g['log_leave_name_regex'])
    for stream in result:
        for ts, line in stream.get('values', []):
            mj = re_join.search(line)
            ml = re_leave.search(line)
            if mj:
                eventos.append((int(ts), mj.group(1).strip(), 'in'))
            elif ml:
                eventos.append((int(ts), ml.group(1).strip(), 'out'))
    eventos.sort(key=lambda e: e[0])
    estado = {}
    for ts, nome, tipo in eventos:
        estado[nome] = (tipo == 'in')
    return [nome for nome, online in estado.items() if online]


def get_loki_chat(game, limite=CHAT_LIMIT):
    """Ultimas N mensagens de chat do jogo via Loki."""
    g = GAMES[game]
    if not g.get('chat_filtro') or not g.get('chat_regex'):
        return []
    chat_re = re.compile(g['chat_regex'])
    ns = g['namespace']
    logql = f'{{namespace="{ns}"}} |~ "{g["chat_filtro"]}"'
    result = _loki_query_range(logql, LOKI_WINDOW_HOURS)
    if not result:
        return []
    msgs = []
    for stream in result:
        for ts, line in stream.get('values', []):
            m = chat_re.search(line)
            if not m:
                continue
            nome = m.group(1).strip()
            msg = m.group(2).strip()
            # Filtra linhas que nao sao chat real (ex: entered/exited do Abiotic)
            if game == 'abiotic-factor' and any(x in line for x in ABIOTIC_NAO_CHAT):
                continue
            msgs.append((int(ts), nome, msg))
    msgs.sort(key=lambda x: x[0])
    msgs = msgs[-limite:]
    return [{'nome': n, 'msg': msg} for _, n, msg in msgs]


def get_players(game, ligado):
    if not ligado:
        return [], True
    g = GAMES[game]
    if g.get('fonte_players') is None:
        return [], True
    if g['fonte_players'] == 'rest':
        return get_palworld_players(), True
    elif g['fonte_players'] == 'steam':
        est = get_steam_estado(game)
        if est is None:
            return [], False
        return steam_rotulos(est['jogadores']), True
    elif g['fonte_players'] == 'loki_valheim':
        nomes = get_valheim_players()
        if nomes is None:
            return [], False
        return nomes, True
    elif g['fonte_players'] == 'log_remote':
        n = get_log_remote_players(game)
        if n is None:
            return [], False
        return _enshrouded_combina(n, _enshrouded_nomes_loki()), True
    else:
        nomes = get_loki_players(game)
        if nomes is None:
            return [], False
        return nomes, True

def _enshrouded_conectados(texto):
    """Conta clientes no ultimo bloco 'Session' do log do Enshrouded.
    Cada cliente aparece como 'm#N(...)'; m#0 e o proprio servidor."""
    blocos = texto.split('-------------- Session ----------------')
    if len(blocos) < 2:
        return 0
    ultimo = blocos[-1].split('---------------------------------------')[0]
    return len([m for m in re.findall(r'm#(\d+)\(', ultimo) if m != '0'])


def _enshrouded_nomes_loki():
    """Nomes online do Enshrouded pelo Loki.
    'Player X logged in with' = entrou; 'Remove Player X' = saiu;
    'Running enshrouded-server' (boot do servidor) zera a lista."""
    logql = ('{namespace="enshrouded"} |~ '
             '"logged in with|Remove Player|Running enshrouded-server"')
    result = _loki_query_range(logql, LOKI_WINDOW_HOURS)
    if result is None:
        return None
    r_in = re.compile(r"Player '(.+?)' logged in with")
    r_out = re.compile(r"Remove Player '(.+?)'")
    ev = []
    for st in result:
        for ts, line in st.get('values', []):
            ev.append((int(ts), line))
    ev.sort(key=lambda e: e[0])
    online = []
    for _, line in ev:
        if 'Running enshrouded-server' in line:
            online = []
            continue
        a = r_in.search(line)
        b = r_out.search(line)
        if a:
            if a.group(1) not in online:
                online.append(a.group(1))
        elif b and b.group(1) in online:
            online.remove(b.group(1))
    return online


def _enshrouded_combina(n, nomes):
    """A contagem n (log do pod) manda; o Loki so da nome.
    Faltou nome -> 'Jogador N'. Sobrou nome -> fica com os mais recentes."""
    if not n:
        return []
    nomes = (nomes or [])[-n:]
    return nomes + [f'Jogador {i+1}' for i in range(len(nomes), n)]


def get_log_remote_players(game):
    """Enshrouded: o servidor loga a cada ~30s uma linha de sessao
    'm#0(128): ... remote N (0), limit 256 ...' onde 'remote N' e o numero
    de clientes conectados. Le o log recente do pod e retorna o ultimo N
    (None se nao conseguir ler, 0 se ninguem online)."""
    g = GAMES[game]
    ns = g['namespace']
    try:
        url_pods = f"{K8S_API}/api/v1/namespaces/{ns}/pods"
        r = requests.get(url_pods, headers=_k8s_headers(), verify=_k8s_verify(), timeout=5)
        if r.status_code != 200 or not r.json().get('items'):
            return None
        pod = r.json()['items'][0]['metadata']['name']
        url_log = f"{K8S_API}/api/v1/namespaces/{ns}/pods/{pod}/log?tailLines=400"
        rl = requests.get(url_log, headers=_k8s_headers(), verify=_k8s_verify(), timeout=5)
        if rl.status_code != 200:
            return None
        return _enshrouded_conectados(rl.text)
    except Exception:
        return None


def get_valheim_players():
    """Valheim: rastreia sessoes por SteamID.
    - 'Got connection SteamID X' abre sessao X
    - 'Got character ZDOID from Nome' associa Nome ao ultimo SteamID aberto
    - 'Closing socket X' fecha a sessao X
    Retorna lista de nomes online."""
    import re
    logql = ('{namespace="valheim"} |~ '
    '"Got connection SteamID|Got character ZDOID from|Closing socket"')
    result = _loki_query_range(logql, LOKI_WINDOW_HOURS)
    if result is None:
        return None
    re_sid   = re.compile(r'Got connection SteamID (\d+)')
    re_char  = re.compile(r'Got character ZDOID from (.+?) :')
    re_close = re.compile(r'Closing socket (\d+)')
    # Junta todas as linhas de todos os streams e ordena por timestamp
    eventos = []
    for stream in result:
        for ts, line in stream.get('values', []):
            eventos.append((int(ts), line))
    eventos.sort(key=lambda x: x[0])
    online = {}              # steamid -> nome
    last_open_no_name = None
    for ts, line in eventos:
        m_sid = re_sid.search(line)
        m_char = re_char.search(line)
        m_close = re_close.search(line)
        if m_sid:
            sid = m_sid.group(1)
            online[sid] = None
            last_open_no_name = sid
        elif m_char:
            nome = m_char.group(1).strip()
            if last_open_no_name:
                online[last_open_no_name] = nome
                last_open_no_name = None
        elif m_close:
            online.pop(m_close.group(1), None)
    return [n for n in online.values() if n]


# ---- Host Steam: linhas do sidecar steam-logs (k8s/games/steam-host/base/steam-log-tail.sh) ----
# Mesma logica do monitoring/game-exporter/exporter.py (steam_estado_de): mudou
# la, muda aqui.
R_ST_ADD = re.compile(r'Game process added : AppID (\d+)')
R_ST_DEL = re.compile(r'Game process removed: AppID (\d+)')
R_ST_MANIFEST = re.compile(r'^\[appmanifest\] (\d+) "(.*)"$')
R_ST_GAME = re.compile(r'\] Game: (.+) \((\d+)\)$')
R_ST_START = re.compile(r'Streaming started to (.*?) at \S+, audio channels')
R_ST_CTRL_ON = re.compile(r'controller device opened for index (\d+)')
R_ST_CTRL_OFF = re.compile(r'Controller (\d+) disconnected')
R_ST_CONTA = re.compile(r'^\[conta\] "(.*)"$')  # PersonaName da conta logada (sidecar)
STEAM_PAREAR_NS = 10 * 10**9  # controle virtual abre ~1 s depois do Streaming started


def steam_estado_de(linhas):
    """Estado do host Steam a partir das linhas [(ts_ns, linha)] do sidecar de UM pod.
    Jogo: 'Game process added/removed'. Sessao: 'Streaming started to <nome>' e
    dona do proximo controle virtual aberto em ate 10 s e termina no
    'Controller K disconnected'; host ou convidado pelo ultimo 'capture only
    gameID' (Clearing = host, Setting = convidado do Remote Play Together).
    Host: nome da conta logada ([conta] do sidecar) no lugar do aparelho.
    Moonlight pelo Sunshine. 'Client version' (Steam reabriu) zera jogo e sessoes.
    Retorna {'jogos': {appid: nome}, 'jogadores': [(nome, tipo)]}."""
    nomes, jogos, sessoes = {}, {}, {}
    pendente, proximo, moon, ordem = None, 'host', 0, 0
    conta = None  # PersonaName da conta logada no host ([conta] do sidecar)
    for ts, linha in sorted(linhas, key=lambda x: x[0]):
        if '] Client version: ' in linha and linha.startswith('[console]'):
            jogos, sessoes, pendente, proximo = {}, {}, None, 'host'
            continue
        m = R_ST_CONTA.match(linha)
        if m:
            conta = m.group(1)  # nao zera no 'Client version': a conta segue a mesma
            continue
        m = R_ST_MANIFEST.match(linha)
        if m:
            nomes[m.group(1)] = m.group(2)
            continue
        m = R_ST_ADD.search(linha)
        if m:
            jogos[m.group(1)] = True
            continue
        m = R_ST_DEL.search(linha)
        if m:
            jogos.pop(m.group(1), None)
            continue
        m = R_ST_GAME.search(linha)
        if m:
            if m.group(2) != '0':
                nomes.setdefault(m.group(2), m.group(1).strip())
            continue
        if 'Clearing capture only gameID' in linha:
            proximo = 'host'
            continue
        if 'Setting capture only gameID to' in linha:
            proximo = 'convidado'
            continue
        m = R_ST_START.search(linha)
        if m:
            ordem += 1
            pendente = (ts, ordem, m.group(1).strip(), proximo)
            continue
        m = R_ST_CTRL_ON.search(linha)
        if m:
            if pendente and ts - pendente[0] <= STEAM_PAREAR_NS:
                sessoes[m.group(1)] = pendente[1:]
            pendente = None
            continue
        m = R_ST_CTRL_OFF.search(linha)
        if m:
            sessoes.pop(m.group(1), None)
            continue
        if linha.startswith('[sunshine]'):
            if 'Configuration UI available' in linha:
                moon = 0
            elif 'CLIENT DISCONNECTED' in linha:
                moon = max(0, moon - 1)
            elif 'CLIENT CONNECTED' in linha:
                moon += 1
    peso = {'host': 0, 'convidado': 1}
    jogadores, n_conv = [], 0
    for _, nome, tipo in sorted(sessoes.values(), key=lambda x: (peso[x[2]], x[0])):
        if tipo == 'convidado':
            n_conv += 1
            nome = nome or f'Convidado {n_conv}'
        if tipo == 'host':
            # o Steam Link so loga o aparelho; quem joga no host e a conta logada nele
            nome = conta or nome
        jogadores.append((nome or 'Host', tipo))
    for i in range(moon):
        jogadores.append(('Moonlight' if i == 0 else f'Moonlight {i + 1}', 'moonlight'))
    return {'jogos': {a: nomes.get(a, f'App {a}') for a in jogos}, 'jogadores': jogadores}


def steam_rotulos(jogadores):
    """Texto das etiquetas do card: host = dispositivo do Steam Link."""
    icone = {'host': '📱', 'convidado': '👥', 'moonlight': '🌙'}
    return [f"{icone.get(t, '')} {n}".strip() for n, t in jogadores]


def get_steam_estado(game):
    """Estado do host Steam (steam_estado_de) do pod atual, ou None se nao deu
    para saber (API do k8s ou Loki fora). Sem pod de pe: estado vazio."""
    g = GAMES[game]
    ns = g['namespace']
    try:
        url = f"{K8S_API}/api/v1/namespaces/{ns}/pods?labelSelector=app%3D{g['deployment']}"
        r = requests.get(url, headers=_k8s_headers(), verify=_k8s_verify(), timeout=5)
        if r.status_code != 200:
            return None
        pods = [p['metadata']['name'] for p in r.json().get('items', [])
                if not p['metadata'].get('deletionTimestamp')
                and p.get('status', {}).get('phase') in ('Running', 'Pending')]
    except Exception:
        return None
    if not pods:
        return {'jogos': {}, 'jogadores': []}
    logql = f'{{namespace="{ns}", container="steam-logs", pod="{pods[0]}"}}'
    result = _loki_query_range(logql, STEAM_LOKI_WINDOW_HOURS, direction='backward', limit=5000)
    if result is None:
        return None
    # backward = mais novo primeiro: inverte para o sort estavel manter a ordem
    # original em empates de timestamp
    linhas = [(int(ts), l) for st in result for ts, l in st.get('values', [])]
    linhas.reverse()
    return steam_estado_de(linhas)


def get_tunnel_url():
    return os.environ.get('TUNNEL_URL')


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get('role') != 'admin':
            return '<p><strong class="status-offline">Acesso negado: apenas administrador.</strong></p>', 403
        return f(*args, **kwargs)
    return decorated


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        user = request.form['username']
        pw = request.form['password']
        if user == USERNAME and pw == PASSWORD:
            session['user'] = USERNAME
            session['role'] = 'admin'
            return redirect(url_for('dashboard'))
        if GUEST_USERNAME and user == GUEST_USERNAME and pw == GUEST_PASSWORD:
            session['user'] = GUEST_USERNAME
            session['role'] = 'guest'
            return redirect(url_for('dashboard'))
        return render_template('login.html', error='Credenciais inválidas')
    return render_template('login.html')


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/')
@login_required
def dashboard():
    return render_template(
        'dashboard.html',
        games=GAMES,
        games_com_save=GAMES_COM_SAVE,
        tunnel_url=get_tunnel_url(),
        grafana_base=os.environ.get('GRAFANA_BASE', 'https://grafana.areis-solution.com'),
        argocd_base=os.environ.get('ARGOCD_BASE', 'https://argocd.areis-solution.com'),
    )


@app.route('/status-fragment')
@login_required
def status_fragment():
    online = pc_online()
    state = load_state()
    shutting_down = is_shutting_down(state)
    # Durante a janela de shutdown, mostra "desligando" mesmo se o ping responder
    waking = not online and not shutting_down and is_waking(state)
    if shutting_down:
        online = False  # nao mostra "online" enquanto desliga
    is_admin = session.get('role') == 'admin'
    return render_template('_status.html', online=online, waking=waking,
                           shutting_down=shutting_down, state=state, is_admin=is_admin,
                           gpu_falhou=gpu_falhou(state, online),
                           religando=_religando_ativo(state))


@app.route('/game-fragment/<game>')
@login_required
def game_fragment(game):
    if game not in GAMES:
        return '', 404
    g = GAMES[game]
    online = pc_online()
    replicas = get_game_replicas(game) if online else None
    pendente, pronto, gpu_caiu = False, False, False
    if g.get('tipo') == 'stream':
        state = load_state()
        pendente = play_pendente(state, game)
        # Aviso de GPU caida vale ate o PC reiniciar (offline limpa)
        gpu_caiu = online and (bool(state.get('gpu_caiu')) or gpu_falhou(state, online))
        if not online and state.pop('gpu_caiu', None):
            save_state(state)
        if pendente and online and replicas is not None and not outro_stream_ligado(game):
            # PC subiu depois do "Jogar": liga o pod (k8s pode demorar a
            # responder logo apos o boot; tenta de novo no proximo refresh)
            if replicas or scale_game(game, 1):
                replicas = replicas or 1
                state.pop('play_pending', None)
                save_state(state)
                pendente = False
    ligado = bool(replicas) if replicas is not None else False
    if g.get('tipo') == 'stream' and ligado:
        estado = stream_estado(game)
        pronto = estado == 'pronto'
        if estado == 'gpu':
            # Sem GPU o ReplicaSet recria o pod sem parar (milhares de pods
            # Failed). Desliga e avisa: precisa reiniciar o PC.
            scale_game(game, 0)
            ligado, gpu_caiu = False, True
            state = load_state()
            state['gpu_caiu'] = datetime.utcnow().isoformat()
            save_state(state)
    bloqueado_por, helper = None, None
    if g.get('tipo') == 'stream' and online:
        if not ligado:
            bloqueado_por = outro_stream_ligado(game)
        elif pronto:
            r = helper_get(game, '/status')
            helper = r.json() if r is not None else None
    steam_jogo = None
    if g.get('fonte_players') == 'steam':
        # uma consulta so: jogo aberto + quem esta jogando (sidecar steam-logs)
        est = get_steam_estado(game) if (online and ligado) else {'jogos': {}, 'jogadores': []}
        fonte_ok = est is not None
        players = steam_rotulos(est['jogadores']) if est else []
        if est and est['jogos']:
            steam_jogo = ', '.join(sorted(est['jogos'].values()))
    else:
        players, fonte_ok = get_players(game, ligado) if online else ([], True)
    metrics = get_palworld_metrics() if (online and ligado and g['fonte_players'] == 'rest') else None
    chat = get_loki_chat(game)  # sempre, mesmo desligado (mostra historico)
    host = get_public_host()
    if g.get('tipo') == 'stream':
        endereco = g['ip_local']  # Moonlight: so na rede local
    elif g.get('so_ip'):
        endereco = host  # porta padrao: no jogo basta o IP
    else:
        endereco = f"{host}:{g['porta_conexao']}"
    is_admin = session.get('role') == 'admin'
    return render_template(
        '_game.html',
        game=game, g=g, online=online, ligado=ligado,
        players=players, fonte_ok=fonte_ok, metrics=metrics,
        endereco=endereco, is_admin=is_admin, chat=chat,
        pendente=pendente, pronto=pronto, gpu_caiu=gpu_caiu,
        gpu_agente=g.get('tipo') == 'stream' and gpu_falhou(load_state(), online),
        bloqueado_por=bloqueado_por, helper=helper, steam_jogo=steam_jogo,
    )


@app.route('/game/<game>/login-qr')
@login_required
@admin_required
def game_login_qr(game):
    """Trecho atualizado a cada 5 s no card: QR do login da Steam do host."""
    if game not in GAMES or GAMES[game].get('tipo') != 'stream':
        return '', 404
    r = helper_get(game, '/status')
    if r is None or not r.json().get('login'):
        return ('<p><small style="color: var(--pico-muted-color);">Sem login pendente '
                '(ou a Steam ainda está abrindo).</small></p>')
    t = int(datetime.utcnow().timestamp())
    return (f'<img src="/game/{game}/login.png?t={t}" alt="QR de login da Steam" '
            'style="max-width: 100%; border-radius: 0.4rem;">')


@app.route('/game/<game>/login.png')
@login_required
@admin_required
def game_login_png(game):
    """Proxy da janela de login (so ela) servida pelo steam-host-helper."""
    if game not in GAMES or GAMES[game].get('tipo') != 'stream':
        return '', 404
    r = helper_get(game, '/login.png', timeout=8)
    if r is None:
        return '', 404
    return r.content, 200, {'Content-Type': 'image/png', 'Cache-Control': 'no-store'}


@app.route('/game/<game>/start', methods=['POST'])
@login_required
def game_start(game):
    if game not in GAMES:
        return '', 404
    if GAMES[game].get('tipo') == 'stream':
        return game_play(game)
    scale_game(game, 1)
    return game_fragment(game)


@app.route('/game/<game>/play', methods=['POST'])
@login_required
def game_play(game):
    """Um clique (tipo stream): liga o PC se preciso e sobe o pod."""
    if game not in GAMES or GAMES[game].get('tipo') != 'stream':
        return '', 404
    state = load_state()
    if is_shutting_down(state):
        return game_fragment(game)  # PC desligando: WoL agora se perderia
    if pc_online():
        if state.get('gpu_ok') is False:
            return game_fragment(game)  # agente viu Xid 79: so reiniciando o PC
        if outro_stream_ligado(game):
            return game_fragment(game)  # card mostra qual esta ligado
        scale_game(game, 1)
        update_state(play_pending=None, gpu_caiu=None)
    else:
        update_state(play_pending={'game': game, 'since': datetime.utcnow().isoformat()},
                     gpu_caiu=None)
        ligar_pc()
    return game_fragment(game)


@app.route('/game/<game>/stop', methods=['POST'])
@login_required
@admin_required
def game_stop(game):
    if game not in GAMES:
        return '', 404
    scale_game(game, 0)
    return game_fragment(game)


@app.route('/wol', methods=['POST'])
@login_required
def wol():
    # ?travado=1 (admin): sequencia de varios WoL mesmo sem o painel ter
    # registrado o desligamento travado (ex.: PC travou sozinho)
    forcar = request.args.get('travado') == '1' and session.get('role') == 'admin'
    ligar_pc(forcar_travado=forcar)
    return ''


@app.route('/shutdown', methods=['POST'])
@login_required
@admin_required
def shutdown():
    # steam-host nao deve voltar ligado no proximo boot (sessao Steam aberta
    # e GPU ocupada sem ninguem jogando). Melhor esforco: falha nao impede.
    for game, g in GAMES.items():
        if g.get('tipo') == 'stream':
            scale_game(game, 0)
    try:
        result = subprocess.run(
            ['ssh', '-o', 'ConnectTimeout=5', '-o', 'StrictHostKeyChecking=no',
             f'{PC_SSH_USER}@{PC_LOCAL_IP}', 'sudo shutdown now'],
            capture_output=True, text=True, timeout=10)
        if result.returncode == 0:
            # Marca o estado "desligando" para o painel mostrar corretamente
            state = load_state()
            if state.get('gpu_ok') is False or state.get('gpu_caiu'):
                state['desligou_travado'] = True
            state['shutting_down'] = True
            state['shutting_down_since'] = datetime.utcnow().isoformat()
            state['waking'] = False
            state['waking_since'] = None
            state.pop('play_pending', None)
            state.pop('gpu_caiu', None)
            save_state(state)
            return render_template('_status.html', online=False, waking=False,
                                   shutting_down=True, state=state,
                                   is_admin=session.get('role') == 'admin')
        return f'<p><strong class="status-offline">Erro ao desligar: {result.stderr[:100]}</strong></p>'
    except Exception as e:
        return f'<p><strong class="status-offline">Erro: {str(e)[:100]}</strong></p>'


@app.route('/api/register', methods=['POST'])
def register():
    if REGISTER_TOKEN:
        auth = request.headers.get('Authorization', '')
        if auth != f'Bearer {REGISTER_TOKEN}':
            return {'error': 'unauthorized'}, 401
    data = request.get_json(silent=True) or {}
    # Atualiza so os campos do agente: sobrescrever o state inteiro apagava
    # play_pending/gpu_caiu/desligou_travado a cada minuto
    with _state_lock:
        state = load_state()
        state.update({'ip': data.get('ip'), 'services': data.get('services', []),
                      'last_seen': datetime.utcnow().isoformat(),
                      'waking': False, 'waking_since': None,
                      'gpu_ok': data.get('gpu_ok'), 'gpu_erro': data.get('gpu_erro', '')})
        state.pop('religando', None)
        state.pop('desligou_travado', None)  # agente rodando = PC ligou
        save_state(state)
    return {'ok': True}


@app.route('/backup/start', methods=['POST'])
@login_required
@admin_required
def backup_start():
    import json as _json
    nome = f"backup-manual-{int(datetime.utcnow().timestamp())}"
    url_cj = f"{K8S_API}/apis/batch/v1/namespaces/backup/cronjobs/wol-backup"
    r = requests.get(url_cj, headers=_k8s_headers(), verify=_k8s_verify(), timeout=5)
    if r.status_code != 200:
        return '<p><strong class="status-offline">Erro ao ler CronJob.</strong></p>'
    job_spec = r.json()['spec']['jobTemplate']['spec']   # herda labels (vault-inject), backoffLimit e volumes do CronJob
    job_spec['ttlSecondsAfterFinished'] = 86400          # o status mostra so os 3 ultimos; sem TTL os Jobs acumulam
    body = {"apiVersion": "batch/v1", "kind": "Job",
            "metadata": {"name": nome, "namespace": "backup"}, "spec": job_spec}
    url_job = f"{K8S_API}/apis/batch/v1/namespaces/backup/jobs"
    headers = _k8s_headers(); headers['Content-Type'] = 'application/json'
    r2 = requests.post(url_job, headers=headers, data=_json.dumps(body),
                       verify=_k8s_verify(), timeout=8)
    if r2.status_code in (200, 201):
        return ('<p><strong class="status-online">✅ Backup iniciado!</strong></p>'
                '<div hx-get="/backup/status" hx-trigger="load, every 10s" hx-swap="innerHTML"></div>')
    return f'<p><strong class="status-offline">Erro ao criar job: {r2.status_code}</strong></p>'


@app.route('/backup/status')
@login_required
def backup_status():
    url = f"{K8S_API}/apis/batch/v1/namespaces/backup/jobs"
    r = requests.get(url, headers=_k8s_headers(), verify=_k8s_verify(), timeout=5)
    if r.status_code != 200:
        return '<p><small>Status indisponivel.</small></p>'
    jobs = r.json().get('items', [])
    jobs.sort(key=lambda j: j['metadata'].get('creationTimestamp', ''), reverse=True)
    linhas = []
    for j in jobs[:3]:
        nome = j['metadata']['name']
        st = j.get('status', {})
        if st.get('succeeded'): estado = '✅ Concluido'
        elif st.get('active'): estado = '⏳ Rodando...'
        elif st.get('failed'): estado = '❌ Falhou'
        else: estado = '… Iniciando'
        linhas.append(f'<li>{nome}: {estado}</li>')
    return '<ul style="font-size:0.85rem;">' + ''.join(linhas) + '</ul>'

# =====================================================================
# ROTAS DE BACKUP/RESTORE/RESET POR JOGO
# Inserir estas rotas no app.py (antes do if __name__ == '__main__')
# =====================================================================

def _criar_job_ops(nome, script_key, env_extra):
    """Cria um Job na namespace backup que roda um dos scripts de
    backup-ops-scripts, com as credenciais do Vault injetadas e os
    volumes dos saves montados. env_extra: dict de variaveis (JOGO, etc)."""
    import json as _json
    env_list = [{"name": k, "value": v} for k, v in env_extra.items()]
    body = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": nome, "namespace": "backup"},
        "spec": {
            "backoffLimit": 1,
            "ttlSecondsAfterFinished": 86400,   # sem TTL os Jobs do painel acumulavam (limpeza de 2026-12-01)
            "template": {
                # vault-inject: o webhook do injector so atende pods com este label (k8s/vault/values.yaml)
                "metadata": {"labels": {"vault-inject": "true"}, "annotations": {
                    "vault.hashicorp.com/agent-inject": "true",
                    "vault.hashicorp.com/role": "backup",
                    "vault.hashicorp.com/agent-inject-secret-restic-password": "wol/data/backup",
                    "vault.hashicorp.com/agent-inject-template-restic-password":
                        '{{- with secret "wol/data/backup" -}}\n{{ index .Data.data "restic-password" }}\n{{- end -}}',
                    "vault.hashicorp.com/agent-inject-secret-rclone-conf-b64": "wol/data/rclone",
                    "vault.hashicorp.com/agent-inject-template-rclone-conf-b64":
                        '{{- with secret "wol/data/rclone" -}}\n{{ index .Data.data "rclone-conf-b64" }}\n{{- end -}}',
                    "vault.hashicorp.com/agent-pre-populate-only": "true",
                }},
                "spec": {
                    "serviceAccountName": "backup-sa",
                    "restartPolicy": "Never",
                    "containers": [{
                        "name": "ops",
                        "image": "restic/restic:latest",
                        "command": ["/bin/sh", "-c"],
                        "args": [f"apk add --no-cache rclone bash coreutils >/dev/null 2>&1 || true; bash /scripts/{script_key}"],
                        "env": env_list,
                        "volumeMounts": [
                            {"name": "scripts", "mountPath": "/scripts"},
                            {"name": "palworld", "mountPath": "/data/palworld"},
                            {"name": "abiotic", "mountPath": "/data/abiotic-factor"},
                            {"name": "valheim", "mountPath": "/data/valheim"},
                            {"name": "enshrouded", "mountPath": "/data/enshrouded"},
                        ],
                    }],
                    "volumes": [
                        {"name": "scripts", "configMap": {"name": "backup-ops-scripts", "defaultMode": 493}},
                        {"name": "palworld", "hostPath": {"path": "/var/lib/rancher/palworld", "type": "DirectoryOrCreate"}},
                        {"name": "abiotic", "hostPath": {"path": "/var/lib/rancher/abiotic-factor", "type": "DirectoryOrCreate"}},
                        {"name": "valheim", "hostPath": {"path": "/var/lib/rancher/valheim", "type": "DirectoryOrCreate"}},
                        {"name": "enshrouded", "hostPath": {"path": "/var/lib/rancher/enshrouded/server/savegame", "type": "DirectoryOrCreate"}},
                    ],
                },
            },
        },
    }
    url = f"{K8S_API}/apis/batch/v1/namespaces/backup/jobs"
    headers = _k8s_headers(); headers['Content-Type'] = 'application/json'
    r = requests.post(url, headers=headers, data=_json.dumps(body), verify=_k8s_verify(), timeout=8)
    return r.status_code in (200, 201)


# ---- Backup de um jogo especifico ----
@app.route('/backup/game/<game>', methods=['POST'])
@login_required
@admin_required
def backup_game(game):
    if game not in GAMES_COM_SAVE:
        return '', 404
    ns = GAMES[game]['namespace']
    nome = f"bkp-{ns}-{int(datetime.utcnow().timestamp())}"
    ok = _criar_job_ops(nome, "backup-game.sh", {"JOGO": ns})
    if ok:
        return (f'<p><strong class="status-online">✅ Backup de {GAMES[game]["nome"]} iniciado!</strong></p>'
                '<div hx-get="/backup/status" hx-trigger="load, every 10s" hx-swap="innerHTML"></div>')
    return '<p><strong class="status-offline">Erro ao iniciar backup.</strong></p>'


# ---- Reset de um jogo (backup automatico + apaga save) ----
@app.route('/backup/reset/<game>', methods=['POST'])
@login_required
@admin_required
def reset_game(game):
    if game not in GAMES_COM_SAVE:
        return '', 404
    ns = GAMES[game]['namespace']
    # Desliga o servidor antes (nao pode apagar save com jogo rodando)
    scale_game(game, 0)
    nome = f"reset-{ns}-{int(datetime.utcnow().timestamp())}"
    ok = _criar_job_ops(nome, "reset-game.sh", {"JOGO": ns})
    if ok:
        return (f'<p><strong class="status-online">✅ Reset de {GAMES[game]["nome"]} iniciado!</strong></p>'
                '<p><small>Backup de seguranca feito + save apagado. '
                'Ligue o servidor para criar o mundo novo.</small></p>'
                '<div hx-get="/backup/status" hx-trigger="load, every 10s" hx-swap="innerHTML"></div>')
    return '<p><strong class="status-offline">Erro ao resetar.</strong></p>'


# ---- Restore: listar snapshots disponiveis de um jogo ----
# Como listar snapshots exige rodar restic, usamos um Job que grava o
# resultado num ConfigMap OU consultamos via um Job de listagem.
# Abordagem simples: o painel dispara um job de listagem que escreve a
# saida nos logs, e o painel le os logs.
@app.route('/backup/list/<game>')
@login_required
@admin_required
def backup_list(game):
    if game not in GAMES_COM_SAVE:
        return '', 404
    ns = GAMES[game]['namespace']
    # Dispara um job efemero que lista os snapshots em JSON nos logs
    import json as _json
    nome = f"list-{ns}-{int(datetime.utcnow().timestamp())}"
    script = (
        'export RESTIC_PASSWORD="$(cat /vault/secrets/restic-password)"; '
        'mkdir -p ~/.config/rclone; '
        'base64 -d /vault/secrets/rclone-conf-b64 > ~/.config/rclone/rclone.conf; '
        'apk add --no-cache rclone >/dev/null 2>&1 || true; '
        f'restic -o rclone.connections=1 -r rclone:gdrive:wol-backups snapshots '
        f'--tag manual-{ns} --tag pre-reset-{ns} --tag auto-$(date +%Y%m%d) --json 2>/dev/null || '
        f'restic -o rclone.connections=1 -r rclone:gdrive:wol-backups snapshots --json'
    )
    # (a listagem completa e filtrada no painel)
    body = {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"name": nome, "namespace": "backup"},
        "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 120,
            "template": {"metadata": {"labels": {"vault-inject": "true"}, "annotations": {
                    "vault.hashicorp.com/agent-inject": "true",
                    "vault.hashicorp.com/role": "backup",
                    "vault.hashicorp.com/agent-inject-secret-restic-password": "wol/data/backup",
                    "vault.hashicorp.com/agent-inject-template-restic-password":
                        '{{- with secret "wol/data/backup" -}}\n{{ index .Data.data "restic-password" }}\n{{- end -}}',
                    "vault.hashicorp.com/agent-inject-secret-rclone-conf-b64": "wol/data/rclone",
                    "vault.hashicorp.com/agent-inject-template-rclone-conf-b64":
                        '{{- with secret "wol/data/rclone" -}}\n{{ index .Data.data "rclone-conf-b64" }}\n{{- end -}}',
                    "vault.hashicorp.com/agent-pre-populate-only": "true"}},
                "spec": {"serviceAccountName": "backup-sa", "restartPolicy": "Never",
                    "containers": [{"name": "list", "image": "restic/restic:latest",
                        "command": ["/bin/sh", "-c"], "args": [script]}]}}}}
    url = f"{K8S_API}/apis/batch/v1/namespaces/backup/jobs"
    headers = _k8s_headers(); headers['Content-Type'] = 'application/json'
    requests.post(url, headers=headers, data=_json.dumps(body), verify=_k8s_verify(), timeout=8)
    # Retorna um placeholder que faz polling do resultado
    return (f'<p><small>Buscando backups de {GAMES[game]["nome"]}...</small></p>'
            f'<div hx-get="/backup/list-result/{game}/{nome}" hx-trigger="load delay:6s, every 5s" hx-swap="innerHTML"></div>')


@app.route('/backup/list-result/<game>/<jobname>')
@login_required
@admin_required
def backup_list_result(game, jobname):
    import json as _json
    if game not in GAMES_COM_SAVE:
        return '', 404
    ns = GAMES[game]['namespace']
    # Le os logs do pod do job de listagem
    url_pods = f"{K8S_API}/api/v1/namespaces/backup/pods?labelSelector=job-name={jobname}"
    r = requests.get(url_pods, headers=_k8s_headers(), verify=_k8s_verify(), timeout=5)
    if r.status_code != 200 or not r.json().get('items'):
        return '<p><small>Ainda buscando...</small></p>'
    pod = r.json()['items'][0]['metadata']['name']
    url_log = f"{K8S_API}/api/v1/namespaces/backup/pods/{pod}/log?container=list"
    rl = requests.get(url_log, headers=_k8s_headers(), verify=_k8s_verify(), timeout=5)
    if rl.status_code != 200 or not rl.text.strip():
        return '<p><small>Ainda buscando...</small></p>'
    # Parse do JSON do restic
    try:
        linha = [l for l in rl.text.splitlines() if l.strip().startswith('[')]
        snaps = _json.loads(linha[-1]) if linha else []
    except Exception:
        return '<p><small>Ainda processando...</small></p>'
    # Filtra snapshots que contem este jogo
    itens = []
    for s in snaps:
        paths = s.get('paths', [])
        if any(f"/data/{ns}" in p for p in paths):
            sid = s.get('short_id', s.get('id', '')[:8])
            tempo = s.get('time', '')[:19].replace('T', ' ')
            tags = ', '.join(s.get('tags', []))
            itens.append((sid, tempo, tags))
    if not itens:
        return '<p><small>Nenhum backup encontrado para este jogo.</small></p>'
    linhas = []
    for sid, tempo, tags in itens[-15:][::-1]:
        linhas.append(
            f'<tr><td>{tempo}</td><td><small>{tags}</small></td>'
            f'<td><form hx-post="/backup/restore/{game}/{sid}" hx-target="#backup-ops-box" '
            f'hx-swap="innerHTML" hx-confirm="Restaurar {GAMES[game]["nome"]} do backup de {tempo}? '
            f'O save atual sera substituido.">'
            f'<button class="outline" style="padding:0.1rem 0.5rem;margin:0;">Restaurar</button>'
            f'</form></td></tr>')
    return ('<table style="font-size:0.82rem;"><thead><tr><th>Data/Hora</th><th>Tag</th><th></th></tr></thead>'
            '<tbody>' + ''.join(linhas) + '</tbody></table>')


# ---- Restore de um jogo a partir de um snapshot ----
@app.route('/backup/restore/<game>/<snapshot>', methods=['POST'])
@login_required
@admin_required
def restore_game(game, snapshot):
    if game not in GAMES_COM_SAVE:
        return '', 404
    ns = GAMES[game]['namespace']
    # Desliga o servidor antes de restaurar
    scale_game(game, 0)
    nome = f"restore-{ns}-{int(datetime.utcnow().timestamp())}"
    ok = _criar_job_ops(nome, "restore-game.sh", {"JOGO": ns, "SNAPSHOT_ID": snapshot})
    if ok:
        return (f'<p><strong class="status-online">✅ Restore de {GAMES[game]["nome"]} iniciado!</strong></p>'
                f'<p><small>Restaurando snapshot {snapshot}. '
                'Ligue o servidor quando concluir.</small></p>'
                '<div hx-get="/backup/status" hx-trigger="load, every 10s" hx-swap="innerHTML"></div>')
    return '<p><strong class="status-offline">Erro ao restaurar.</strong></p>'

# ---- Enviar mensagem (broadcast) no Palworld via REST API ----
@app.route('/game/palworld/announce', methods=['POST'])
@login_required
@admin_required
def palworld_announce():
    msg = (request.form.get('mensagem') or '').strip()
    if not msg:
        return '<p><small class="status-offline">Digite uma mensagem.</small></p>'
    if not PALWORLD_API_URL:
        return '<p><small class="status-offline">API do Palworld indisponível.</small></p>'
    try:
        resp = requests.post(
            f'{PALWORLD_API_URL}/v1/api/announce',
            json={'message': msg},
            auth=(PALWORLD_API_USER, PALWORLD_API_PASS), timeout=4)
        if resp.status_code in (200, 204):
            return f'<p><small class="status-online">✅ Enviado: {msg}</small></p>'
        return f'<p><small class="status-offline">Erro {resp.status_code} ao enviar.</small></p>'
    except Exception as e:
        return f'<p><small class="status-offline">Erro: {str(e)[:80]}</small></p>'


# ---- Outros comandos RCON/API do Palworld (referencia p/ depois) ----
# A REST API do Palworld tambem oferece (POST, mesma auth):
#   /v1/api/save                        -> salva o mundo
#   /v1/api/shutdown  {"waittime":30,"message":"..."} -> desliga com aviso
#   /v1/api/kick      {"userid":"...","message":"..."} -> expulsa jogador
#   /v1/api/ban       {"userid":"...","message":"..."} -> bane jogador
# Exemplo:
# @app.route('/game/palworld/save', methods=['POST'])
# @login_required
# @admin_required
# def palworld_save():
#     requests.post(f'{PALWORLD_API_URL}/v1/api/save',
#                   auth=(PALWORLD_API_USER, PALWORLD_API_PASS), timeout=4)
#     return '<p><small>Mundo salvo.</small></p>'
if __name__ == '__main__':
    _st = load_state()
    if _religando_ativo(_st):
        threading.Thread(target=_religar_travado,
                         args=(_st['religando'].get('enviados', 0) + 1,),
                         daemon=True).start()
    app.run(host='0.0.0.0', port=5000, threaded=True)
