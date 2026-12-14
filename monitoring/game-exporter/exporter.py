import os
import re
import time
from datetime import datetime, timedelta

import requests
import urllib3
from prometheus_client import start_http_server, Gauge

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

SA_DIR = '/var/run/secrets/kubernetes.io/serviceaccount'
K8S_API = os.environ.get('K8S_API', 'https://kubernetes.default.svc')
K8S_CA_CERT = os.environ.get('K8S_CA_CERT', f'{SA_DIR}/ca.crt')
LOKI_URL = os.environ.get('LOKI_URL', 'http://loki.monitoring.svc:3100')
LOKI_WINDOW_HOURS = int(os.environ.get('LOKI_WINDOW_HOURS', '12'))
PALWORLD_API_URL = os.environ.get('PALWORLD_API_URL', '')
PALWORLD_API_USER = os.environ.get('PALWORLD_API_USER', 'admin')
PALWORLD_API_PASS = os.environ.get('PALWORLD_API_PASS', '')
SCRAPE_INTERVAL = int(os.environ.get('SCRAPE_INTERVAL', '30'))
# steam-host: eventos do sidecar steam-logs do pod atual (um pod vive dias com o
# jogo aberto; o filtro por pod ja zera o estado quando o pod e recriado)
STEAM_LOKI_WINDOW_HOURS = int(os.environ.get('STEAM_LOKI_WINDOW_HOURS', '168'))
EXPORTER_PORT = int(os.environ.get('EXPORTER_PORT', '9109'))

GAMES = {
    'palworld': {
        'namespace': 'palworld', 'deployment': 'palworld-server',
        'fonte_players': 'rest',
        'log_join': 'joined the server', 'log_leave': 'left the server',
        'log_name_regex': r'(\w[\w .-]*) joined the server',
        'log_leave_name_regex': r'(\w[\w .-]*) left the server',
    },
    'abiotic-factor': {
        'namespace': 'abiotic-factor', 'deployment': 'abiotic-factor-server',
        'fonte_players': 'loki',
        'log_join': 'entered the facility', 'log_leave': 'exited the facility',
        'log_name_regex': r'CHAT LOG:\s+(.+?) has entered the facility',
        'log_leave_name_regex': r'CHAT LOG:\s+(.+?) has exited the facility',
    },
    'valheim': {
        'namespace': 'valheim', 'deployment': 'valheim-server',
        'fonte_players': 'loki_valheim',
    },
    'enshrouded': {
        'namespace': 'enshrouded', 'deployment': 'enshrouded-server',
        'fonte_players': 'log_remote',
    },
    # Steam headless (docs/steam-host.md): jogo aberto e quem esta jogando
    # (host pelo Steam Link/Moonlight + convidados do Remote Play Together)
    'steam-host-01': {
        'namespace': 'steam-host-01', 'deployment': 'steam-host',
        'fonte_players': 'steam',
    },
    'steam-host-02': {
        'namespace': 'steam-host-02', 'deployment': 'steam-host',
        'fonte_players': 'steam',
    },
}

def _read_token():
    t = os.environ.get('K8S_TOKEN', '')
    if t:
        return t
    try:
        with open(f'{SA_DIR}/token') as f:
            return f.read().strip()
    except Exception:
        return ''

def _headers():
    return {'Authorization': f'Bearer {_read_token()}'}

def _verify():
    return K8S_CA_CERT if os.path.exists(K8S_CA_CERT) else False

def get_replicas(game):
    g = GAMES[game]
    try:
        url = f"{K8S_API}/apis/apps/v1/namespaces/{g['namespace']}/deployments/{g['deployment']}"
        r = requests.get(url, headers=_headers(), verify=_verify(), timeout=4)
        if r.status_code == 200:
            return r.json().get('spec', {}).get('replicas', 0)
    except Exception:
        pass
    return None

def _loki_range(logql, hours, direction='forward', limit=2000):
    try:
        end = datetime.utcnow()
        start = end - timedelta(hours=hours)
        params = {'query': logql, 'start': str(int(start.timestamp() * 1e9)),
                  'end': str(int(end.timestamp() * 1e9)), 'limit': str(limit), 'direction': direction}
        r = requests.get(f'{LOKI_URL}/loki/api/v1/query_range', params=params, timeout=6)
        if r.status_code == 200:
            return r.json().get('data', {}).get('result', [])
    except Exception:
        pass
    return None

def palworld_players():
    if not PALWORLD_API_URL:
        return None
    try:
        r = requests.get(f'{PALWORLD_API_URL}/v1/api/players',
                         auth=(PALWORLD_API_USER, PALWORLD_API_PASS), timeout=4)
        if r.status_code == 200:
            return [p.get('name', '?') for p in r.json().get('players', [])]
    except Exception:
        pass
    return None

def loki_players(game):
    g = GAMES[game]
    logql = f'{{namespace="{g["namespace"]}"}} |~ "{g["log_join"]}|{g["log_leave"]}"'
    res = _loki_range(logql, LOKI_WINDOW_HOURS)
    if res is None:
        return None
    rj = re.compile(g['log_name_regex'])
    rl = re.compile(g['log_leave_name_regex'])
    ev = []
    for s in res:
        for ts, line in s.get('values', []):
            mj = rj.search(line)
            ml = rl.search(line)
            if mj:
                ev.append((int(ts), mj.group(1).strip(), 'in'))
            elif ml:
                ev.append((int(ts), ml.group(1).strip(), 'out'))
    ev.sort(key=lambda e: e[0])
    st = {}
    for _, nome, tipo in ev:
        st[nome] = (tipo == 'in')
    return [n for n, on in st.items() if on]

def valheim_players():
    logql = ('{namespace="valheim"} |~ '
             '"Got connection SteamID|Got character ZDOID from|Closing socket"')
    res = _loki_range(logql, LOKI_WINDOW_HOURS)
    if res is None:
        return None
    r_sid = re.compile(r'Got connection SteamID (\d+)')
    r_char = re.compile(r'Got character ZDOID from (.+?) :')
    r_close = re.compile(r'Closing socket (\d+)')
    ev = []
    for s in res:
        for ts, line in s.get('values', []):
            ev.append((int(ts), line))
    ev.sort(key=lambda x: x[0])
    online = {}
    last = None
    for _, line in ev:
        a = r_sid.search(line)
        b = r_char.search(line)
        c = r_close.search(line)
        if a:
            online[a.group(1)] = None
            last = a.group(1)
        elif b:
            if last:
                online[last] = b.group(1).strip()
                last = None
        elif c:
            online.pop(c.group(1), None)
    return [n for n in online.values() if n]

def _enshrouded_conectados(texto):
    """Conta clientes no ultimo bloco 'Session' do log do Enshrouded.
    Cada cliente aparece como 'm#N(...)'; m#0 e o proprio servidor."""
    blocos = texto.split('-------------- Session ----------------')
    if len(blocos) < 2:
        return 0
    ultimo = blocos[-1].split('---------------------------------------')[0]
    return len([m for m in re.findall(r'm#(\d+)\(', ultimo) if m != '0'])


def log_remote_players(game):
    """Enshrouded: le o log recente do pod e extrai o ultimo 'remote N'
    (numero de clientes). Retorna lista de N placeholders, ou None se
    nao conseguir ler o log."""
    g = GAMES[game]
    ns = g['namespace']
    try:
        url_pods = f"{K8S_API}/api/v1/namespaces/{ns}/pods"
        r = requests.get(url_pods, headers=_headers(), verify=_verify(), timeout=4)
        if r.status_code != 200 or not r.json().get('items'):
            return None
        pod = r.json()['items'][0]['metadata']['name']
        url_log = f"{K8S_API}/api/v1/namespaces/{ns}/pods/{pod}/log?tailLines=400"
        rl = requests.get(url_log, headers=_headers(), verify=_verify(), timeout=5)
        if rl.status_code != 200:
            return None
        n = _enshrouded_conectados(rl.text)
        return [f'player{i+1}' for i in range(n)]
    except Exception:
        return None

# ---- steam-host: linhas do sidecar steam-logs (k8s/games/steam-host/base/steam-log-tail.sh) ----
R_ST_ADD = re.compile(r'Game process added : AppID (\d+)')
R_ST_DEL = re.compile(r'Game process removed: AppID (\d+)')
R_ST_MANIFEST = re.compile(r'^\[appmanifest\] (\d+) "(.*)"$')
R_ST_GAME = re.compile(r'\] Game: (.+) \((\d+)\)$')
R_ST_START = re.compile(r'Streaming started to (.*?) at \S+, audio channels')
R_ST_CTRL_ON = re.compile(r'controller device opened for index (\d+)')
R_ST_CTRL_OFF = re.compile(r'Controller (\d+) disconnected')
R_ST_CONTA = re.compile(r'^\[conta\] "(.*)"$')  # PersonaName da conta logada (sidecar)
# O controle virtual da sessao abre ~1 s depois do "Streaming started"
STEAM_PAREAR_NS = 10 * 10**9


def steam_estado_de(linhas):
    """Estado do host Steam a partir das linhas [(ts_ns, linha)] do sidecar de UM pod.

    - Jogo: 'Game process added/removed : AppID N'; nome pelo [appmanifest] ou
      pelo 'Game: <nome> (<appid>)' do streaming_log; sem nome -> 'App N'.
    - Sessao: 'Streaming started to <nome> at ...' e dona do proximo controle
      virtual aberto em ate 10 s ('opened for index K'); termina em
      'Controller K disconnected'. Tipo pelo ultimo 'capture only gameID':
      Clearing -> host (Steam Link), Setting -> convidado (Remote Play Together).
    - Host: nome da conta logada ('[conta] "<PersonaName>"' do sidecar) no lugar
      do aparelho que o Steam Link loga; sem essa linha, o aparelho.
    - Moonlight: CLIENT CONNECTED/DISCONNECTED do Sunshine.
    - Zera: 'Client version' (a Steam abriu de novo) zera jogo e sessoes;
      'Configuration UI available' (Sunshine abriu) zera o Moonlight.
    Retorna {'jogos': {appid: nome}, 'jogadores': [(nome, tipo)]}, tipo em
    host | convidado | moonlight."""
    nomes = {}       # appid -> nome (nao zera: nome do jogo nao muda)
    jogos = {}       # appid -> True
    sessoes = {}     # indice do controle -> (ordem, nome, tipo)
    pendente = None  # (ts, ordem, nome, tipo) esperando o controle
    proximo = 'host'
    moon = 0
    ordem = 0
    conta = None     # PersonaName da conta logada no host ([conta] do sidecar)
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
    jogadores = []
    n_conv = 0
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


def steam_pod_atual(ns):
    """Nome do pod do steam-host que esta de pe ('' se nenhum; None se a API falhou)."""
    try:
        url = f"{K8S_API}/api/v1/namespaces/{ns}/pods?labelSelector=app%3Dsteam-host"
        r = requests.get(url, headers=_headers(), verify=_verify(), timeout=4)
        if r.status_code != 200:
            return None
        for pod in r.json().get('items', []):
            if pod['metadata'].get('deletionTimestamp'):
                continue
            if pod.get('status', {}).get('phase') in ('Running', 'Pending'):
                return pod['metadata']['name']
        return ''
    except Exception:
        return None


def steam_estado(game):
    """Estado do host Steam (ver steam_estado_de) ou None se a deteccao falhou."""
    ns = GAMES[game]['namespace']
    pod = steam_pod_atual(ns)
    if pod is None:
        return None
    if not pod:
        return {'jogos': {}, 'jogadores': []}
    logql = f'{{namespace="{ns}", container="steam-logs", pod="{pod}"}}'
    res = _loki_range(logql, STEAM_LOKI_WINDOW_HOURS, direction='backward', limit=5000)
    if res is None:
        return None
    # backward = mais novo primeiro: inverte para o sort estavel manter a ordem
    # original em empates de timestamp
    linhas = [(int(ts), l) for st in res for ts, l in st.get('values', [])]
    linhas.reverse()
    return steam_estado_de(linhas)


def players_for(game):
    """Retorna (qtd, ok). ok=False = detecção falhou (NÃO confiar no zero)."""
    g = GAMES[game]
    if g['fonte_players'] == 'rest':
        p = palworld_players()
    elif g['fonte_players'] == 'loki_valheim':
        p = valheim_players()
    elif g['fonte_players'] == 'log_remote':
        p = log_remote_players(game)
    else:
        p = loki_players(game)
    if p is None:
        return 0, False
    return len(p), True

m_players = Gauge('game_players_online', 'Jogadores online por jogo', ['game'])
m_up = Gauge('game_server_up', 'Servidor ligado (replicas>0)', ['game'])
m_ok = Gauge('game_detection_ok', 'Deteccao funcionou (1) ou falhou (0)', ['game'])
m_steam_jogo = Gauge('steam_running_game', 'Jogo aberto no host Steam (1 por jogo aberto)',
                     ['instance', 'appid', 'game'])
m_steam_jogador = Gauge('steam_player_online',
                        'Quem esta jogando no host Steam (tipo: host, convidado, moonlight)',
                        ['instance', 'player', 'tipo'])
_steam_series = {}  # instance -> (set de labels de jogo, set de labels de jogador)


def _steam_publica(game, est):
    """Publica o estado e apaga as series que sumiram (jogo fechado, jogador saiu)."""
    jogos = {(game, a, n) for a, n in est['jogos'].items()}
    jogadores = {(game, n, t) for n, t in est['jogadores']}
    antes_j, antes_p = _steam_series.get(game, (set(), set()))
    for lb in antes_j - jogos:
        m_steam_jogo.remove(*lb)
    for lb in antes_p - jogadores:
        m_steam_jogador.remove(*lb)
    for lb in jogos:
        m_steam_jogo.labels(*lb).set(1)
    for lb in jogadores:
        m_steam_jogador.labels(*lb).set(1)
    _steam_series[game] = (jogos, jogadores)


def collect_steam(game, up):
    """Falha na deteccao: ok=0 e os valores anteriores ficam (nunca um zero falso)."""
    est = steam_estado(game) if up else {'jogos': {}, 'jogadores': []}
    if est is None:
        m_ok.labels(game=game).set(0)
        return
    m_players.labels(game=game).set(len(est['jogadores']))
    m_ok.labels(game=game).set(1)
    _steam_publica(game, est)


def collect():
    for game in GAMES:
        rep = get_replicas(game)
        up = 1 if (rep or 0) > 0 else 0
        m_up.labels(game=game).set(up)
        if GAMES[game]['fonte_players'] == 'steam':
            collect_steam(game, up)
        elif up:
            qtd, ok = players_for(game)
            m_players.labels(game=game).set(qtd)
            m_ok.labels(game=game).set(1 if ok else 0)
        else:
            m_players.labels(game=game).set(0)
            m_ok.labels(game=game).set(1)

if __name__ == '__main__':
    start_http_server(EXPORTER_PORT)
    print(f'game-exporter ouvindo em :{EXPORTER_PORT}')
    while True:
        try:
            collect()
        except Exception as e:
            print('erro na coleta:', e)
        time.sleep(SCRAPE_INTERVAL)
