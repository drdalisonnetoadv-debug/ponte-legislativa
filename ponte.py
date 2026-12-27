#!/usr/bin/env python3
"""Ponte Legislativa — monitor contínuo de matérias em tramitação.

Consulta as APIs de dados abertos de:
  * Câmara dos Deputados        (dadosabertos.camara.leg.br)
  * Senado Federal              (legis.senado.leg.br/dadosabertos)
  * Câmara Municipal de Manaus  (SAPL)
  * Assembleia Legislativa do AM (SAPL)
E a lista de edições do Diário Oficial do Município de Manaus (dom.manaus.am.gov.br).

Guarda tudo em SQLite (dados/ponte.db), registra cada nova matéria e cada nova
tramitação como "evento" e gera um painel HTML, um CSV e um JSON de novidades.

Uso:
  python3 ponte.py                    # uma rodada (ideal para cron / GitHub Actions)
  python3 ponte.py --loop 60          # roda para sempre, a cada 60 minutos
  python3 ponte.py --fontes cmm aleam # só algumas casas
  python3 ponte.py --painel           # só regenera o painel a partir do banco

Só usa a biblioteca padrão do Python 3.9+.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
import hashlib
import html
import json
import os
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import re
import ssl
import http.client
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser

RAIZ = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(RAIZ, "dados", "ponte.db")
SAIDA = os.path.join(RAIZ, "saida")
FUSO = timezone(timedelta(hours=-4))  # America/Manaus (sem horário de verão)
UA = "ponte-legislativa/1.0 (monitor de dados abertos)"


def agora() -> datetime:
    return datetime.now(FUSO)


def log(msg: str) -> None:
    print(f"[{agora():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# --------------------------------------------------------------------------- HTTP

CERTS = os.path.join(RAIZ, "dados", "certs")
_ctx_cache: dict[str, ssl.SSLContext] = {}


def _contexto(host: str) -> ssl.SSLContext:
    """Contexto TLS com verificação COMPLETA. Inclui intermediários salvos em dados/certs/
    (servidores como o da CMM omitem o certificado intermediário da cadeia)."""
    if host in _ctx_cache:
        return _ctx_cache[host]
    ctx = ssl.create_default_context(cafile=os.environ.get("SSL_CERT_FILE") or None)
    if os.path.isdir(CERTS):
        for nome in sorted(os.listdir(CERTS)):
            if nome.endswith(".pem"):
                ctx.load_verify_locations(os.path.join(CERTS, nome))
    _ctx_cache[host] = ctx
    return ctx


def _completar_cadeia(host: str) -> bool:
    """Busca o intermediário indicado no próprio certificado (campo AIA "CA Issuers"),
    como fazem os navegadores. A verificação continua obrigatória: o intermediário só
    é aceito se encadear até uma raiz confiável do sistema."""
    try:
        sem_verif = ssl.create_default_context()
        sem_verif.check_hostname = False
        sem_verif.verify_mode = ssl.CERT_NONE  # apenas para LER o certificado, nada é enviado
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy:
            pu = urllib.parse.urlparse(proxy)
            conn = http.client.HTTPSConnection(pu.hostname, pu.port or 80, timeout=30, context=sem_verif)
            conn.set_tunnel(host, 443)
        else:
            conn = http.client.HTTPSConnection(host, 443, timeout=30, context=sem_verif)
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)
        conn.close()
        urls = re.findall(rb"http://[\x21-\x7e]+?\.(?:crt|cer|der|p7c)", der)
        if not urls:
            return False
        req = urllib.request.Request(urls[0].decode(), headers={"User-Agent": UA})
        dado = urllib.request.urlopen(req, timeout=30).read()
        pem = dado.decode() if dado.startswith(b"-----BEGIN") else ssl.DER_cert_to_PEM_cert(dado)
        os.makedirs(CERTS, exist_ok=True)
        with open(os.path.join(CERTS, f"{host}.pem"), "w") as f:
            f.write(pem)
        _ctx_cache.pop(host, None)
        log(f"  cadeia de certificados de {host} completada via AIA ({urls[0].decode()})")
        return True
    except Exception as e:
        log(f"  não foi possível completar a cadeia de {host}: {e}")
        return False


def http_json(url: str, params: dict | None = None, tentativas: int = 4):
    return _http(url, lambda corpo: json.loads(corpo) if corpo.strip() else None,
                 "application/json", params, tentativas)


def http_html(url: str, tentativas: int = 2, timeout: int = 30) -> str:
    return _http(url, str, "text/html", None, tentativas, timeout)


def _http(url: str, converter, aceita: str, params: dict | None, tentativas: int, timeout: int = 60):
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params, doseq=True)
    espera, host, aia = 2, urllib.parse.urlparse(url).hostname, False
    for n in range(tentativas):
        req = urllib.request.Request(url, headers={"Accept": aceita, "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_contexto(host)) as r:
                return converter(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code in (400, 404) or n == tentativas - 1:
                raise
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLCertVerificationError) and not aia:
                aia = True
                if _completar_cadeia(host):
                    continue
            if n == tentativas - 1:
                raise
        except (TimeoutError, ConnectionError, json.JSONDecodeError):
            if n == tentativas - 1:
                raise
        time.sleep(espera)
        espera *= 2


def achar(obj, *chaves, padrao=None):
    """Navega dicts aninhados tolerando ausências: achar(d, 'a', 'b')."""
    for c in chaves:
        if isinstance(obj, dict):
            obj = obj.get(c)
        elif isinstance(obj, list) and isinstance(c, int) and len(obj) > c:
            obj = obj[c]
        else:
            return padrao
        if obj is None:
            return padrao
    return obj


def lista(x):
    if x is None:
        return []
    return x if isinstance(x, list) else [x]


def em_paralelo(funcao, itens, workers: int = 8):
    """Aplica funcao a cada item com várias conexões simultâneas; ignora itens que falharem."""
    def seguro(x):
        try:
            return funcao(x)
        except Exception as e:
            log(f"  item ignorado ({x if not isinstance(x, dict) else x.get('id')}): {e}")
            return None
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for r in ex.map(seguro, itens):
            if r:
                yield r


# --------------------------------------------------------------------------- Banco

ESQUEMA = """
CREATE TABLE IF NOT EXISTS materias (
  casa TEXT NOT NULL, id_externo TEXT NOT NULL,
  sigla TEXT, numero TEXT, ano TEXT, identificacao TEXT, ementa TEXT, autor TEXT,
  situacao TEXT, orgao TEXT, ultima_data TEXT, ultima_texto TEXT, url TEXT,
  em_tramitacao INTEGER DEFAULT 1, destaque INTEGER DEFAULT 0,
  assinatura TEXT, primeira_vez TEXT, atualizado_em TEXT,
  PRIMARY KEY (casa, id_externo)
);
CREATE TABLE IF NOT EXISTS eventos (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  casa TEXT, id_externo TEXT, tipo TEXT, data TEXT, descricao TEXT, registrado_em TEXT
);
CREATE INDEX IF NOT EXISTS ix_eventos_reg ON eventos(registrado_em);
CREATE TABLE IF NOT EXISTS estado (fonte TEXT PRIMARY KEY, ultima_execucao TEXT, ultimo_ok TEXT, ultimo_erro TEXT);
"""


def abrir_db() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(ESQUEMA)
    return con


def salvar(con, casa: str, m: dict, palavras: list[str], rodada: str) -> str | None:
    """Insere/atualiza. Devolve 'nova', 'tramitou' ou None."""
    texto = " ".join(str(m.get(k) or "") for k in ("ementa", "identificacao", "autor")).lower()
    m["destaque"] = int(any(p.lower() in texto for p in palavras))
    assin = hashlib.sha1("|".join(str(m.get(k) or "") for k in
                                  ("situacao", "orgao", "ultima_data", "ultima_texto")).encode()).hexdigest()
    ant = con.execute("SELECT assinatura FROM materias WHERE casa=? AND id_externo=?",
                      (casa, m["id_externo"])).fetchone()
    cols = ["sigla", "numero", "ano", "identificacao", "ementa", "autor", "situacao", "orgao",
            "ultima_data", "ultima_texto", "url", "em_tramitacao", "destaque"]
    if ant is None:
        con.execute(f"INSERT INTO materias (casa,id_externo,{','.join(cols)},assinatura,primeira_vez,atualizado_em)"
                    f" VALUES (?,?,{','.join('?' * len(cols))},?,?,?)",
                    [casa, m["id_externo"], *[m.get(c) for c in cols], assin, rodada, rodada])
        tipo = "nova"
    elif ant["assinatura"] != assin:
        con.execute(f"UPDATE materias SET {','.join(c + '=?' for c in cols)},assinatura=?,atualizado_em=?"
                    " WHERE casa=? AND id_externo=?",
                    [*[m.get(c) for c in cols], assin, rodada, casa, m["id_externo"]])
        tipo = "tramitou"
    else:
        return None
    desc = " — ".join(x for x in (m.get("situacao"), m.get("ultima_texto")) if x)
    con.execute("INSERT INTO eventos (casa,id_externo,tipo,data,descricao,registrado_em) VALUES (?,?,?,?,?,?)",
                (casa, m["id_externo"], tipo, m.get("ultima_data"), desc[:2000], rodada))
    return tipo


# --------------------------------------------------------------------------- Câmara dos Deputados

def fonte_camara(cfg: dict, desde: date, ate: date):
    base = cfg["base"].rstrip("/")
    params = {"dataInicio": desde.isoformat(), "dataFim": ate.isoformat(),
              "itens": 100, "ordem": "DESC", "ordenarPor": "id"}
    if cfg.get("tipos"):
        params["siglaTipo"] = ",".join(cfg["tipos"])
    if cfg.get("uf_autor"):
        params["siglaUfAutor"] = cfg["uf_autor"]
    url, ids = f"{base}/proposicoes", []
    while url and len(ids) < cfg.get("max_materias_por_execucao", 400):
        r = http_json(url, params)
        params = None  # o link "next" já traz os parâmetros
        ids += [p["id"] for p in r.get("dados", [])]
        url = next((l["href"] for l in r.get("links", []) if l.get("rel") == "next"), None)
    def detalhar(pid):
        d = http_json(f"{base}/proposicoes/{pid}")["dados"]
        st = d.get("statusProposicao") or {}
        autor = ""
        try:
            aut = http_json(f"{base}/proposicoes/{pid}/autores").get("dados", [])
            autor = "; ".join(a.get("nome", "") for a in aut[:5]) + (" e outros" if len(aut) > 5 else "")
        except Exception:
            pass
        return {
            "id_externo": str(pid), "sigla": d.get("siglaTipo"), "numero": str(d.get("numero")),
            "ano": str(d.get("ano")), "identificacao": f"{d.get('siglaTipo')} {d.get('numero')}/{d.get('ano')}",
            "ementa": d.get("ementa"), "autor": autor,
            "situacao": st.get("descricaoSituacao") or st.get("descricaoTramitacao"),
            "orgao": st.get("siglaOrgao"), "ultima_data": (st.get("dataHora") or "")[:16].replace("T", " "),
            "ultima_texto": st.get("despacho") or st.get("descricaoTramitacao"),
            "url": f"https://www.camara.leg.br/proposicoesWeb/fichadetramitacao?idProposicao={pid}",
            "em_tramitacao": 1,
        }
    yield from em_paralelo(detalhar, ids[: cfg.get("max_materias_por_execucao", 400)])


# --------------------------------------------------------------------------- Senado Federal

def fonte_senado(cfg: dict, desde: date, ate: date):
    """API nova do Senado (/processo). A antiga (/materia) foi descontinuada."""
    base = cfg["base"].rstrip("/")
    dias = min(30, max(1, (ate - desde).days + 1))
    itens = []
    for sigla in cfg.get("tipos") or [None]:
        p = {"tramitando": "S", "numdias": dias}
        if sigla:
            p["sigla"] = sigla
        itens += lista(http_json(f"{base}/processo", p))
    # mais recentes primeiro, para que o limite por execução corte só o que é mais antigo
    itens.sort(key=lambda x: x.get("dataUltimaAtualizacao") or "", reverse=True)
    def detalhar(it):
        pid = it.get("id")
        informe, orgao = {}, ""
        try:
            det = http_json(f"{base}/processo/{pid}")
            aut = (det.get("autuacoes") or [{}])[0]
            orgao = aut.get("siglaColegiadoControleAtual") or aut.get("nomeColegiadoControleAtual") or ""
            infs = aut.get("informesLegislativos") or []
            informe = max(infs, key=lambda x: x.get("data") or "") if infs else {}
        except Exception:
            pass
        ident = it.get("identificacao") or ""
        sig, _, numano = ident.partition(" ")
        num, _, ano = numano.partition("/")
        return {
            "id_externo": str(pid), "sigla": sig, "numero": num, "ano": ano, "identificacao": ident,
            "ementa": it.get("ementa"), "autor": it.get("autoria"),
            "situacao": it.get("situacaoAtual"), "orgao": orgao,
            "ultima_data": (informe.get("data") or it.get("dataSituacaoAtual") or "")[:16],
            "ultima_texto": informe.get("descricao") or "",
            "url": f"https://www25.senado.leg.br/web/atividade/materias/-/materia/{it.get('codigoMateria')}",
            "em_tramitacao": 1,
        }
    yield from em_paralelo(detalhar, itens[: cfg.get("max_materias_por_execucao", 400)])


# --------------------------------------------------------------------------- SAPL (CMM e ALEAM)

class Sapl:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.cache: dict[str, str] = {}

    def get(self, caminho: str, params=None):
        return http_json(f"{self.base}/api/{caminho.lstrip('/')}", params)

    def nome(self, recurso: str, ident) -> str:
        if ident in (None, ""):
            return ""
        if isinstance(ident, dict):
            return ident.get("__str__") or ident.get("nome") or ident.get("descricao") or ""
        k = f"{recurso}/{ident}"
        if k not in self.cache:
            try:
                d = self.get(f"{recurso}/{ident}/")
                self.cache[k] = d.get("__str__") or d.get("nome") or d.get("descricao") or d.get("sigla") or str(ident)
            except Exception:
                self.cache[k] = str(ident)
        return self.cache[k]

    def paginas(self, caminho: str, params: dict):
        params = dict(params, page=1)
        while True:
            r = self.get(caminho, params)
            if isinstance(r, list):
                yield from r
                return
            yield from r.get("results", [])
            pag = r.get("pagination") or {}
            prox = pag.get("next_page") or (pag.get("links") or {}).get("next") or r.get("next")
            if not prox:
                return
            params["page"] = prox if isinstance(prox, int) else params["page"] + 1


def fonte_sapl(cfg: dict, desde: date, ate: date):
    s = Sapl(cfg["base"])
    limite = cfg.get("max_materias_por_execucao", 300)
    ultimas: dict[int, dict] = {}
    filtros = {"page_size": 100, "o": "-data_tramitacao",
               "data_tramitacao__gte": desde.isoformat(), "data_tramitacao__lte": ate.isoformat()}
    try:
        it = s.paginas("materia/tramitacao/", filtros)
        primeira = next(it, None)
        fonte = [primeira] if primeira else []
        fonte = _encadear(fonte, it)
    except urllib.error.HTTPError:
        # instâncias antigas do SAPL não aceitam alguns filtros: cai para ordenação simples
        fonte = s.paginas("materia/tramitacao/", {"page_size": 100, "o": "-id"})
    for t in fonte:
        dt = (t.get("data_tramitacao") or "")[:10]
        if dt and dt < desde.isoformat():
            # já passamos da janela — em ordem decrescente, podemos parar
            if len(ultimas) or dt < (desde - timedelta(days=60)).isoformat():
                break
            continue
        mid = t.get("materia")
        mid = mid.get("id") if isinstance(mid, dict) else mid
        if mid is None:
            continue
        atual = ultimas.get(mid)
        if atual is None or (dt, t.get("id", 0)) > ((atual.get("data_tramitacao") or "")[:10], atual.get("id", 0)):
            ultimas[mid] = t
        if len(ultimas) >= limite:
            break
    def detalhar(par):
        mid, t = par
        m = s.get(f"materia/materialegislativa/{mid}/")
        sigla = s.nome("materia/tipomaterialegislativa", m.get("tipo"))
        try:
            tipo = s.get(f"materia/tipomaterialegislativa/{m.get('tipo')}/")
            sigla = tipo.get("sigla") or sigla
        except Exception:
            pass
        autores = []
        try:
            for a in s.paginas("materia/autoria/", {"materia": mid, "page_size": 20}):
                if a.get("materia") in (mid, str(mid)) or isinstance(a.get("materia"), dict):
                    autores.append(s.nome("base/autor", a.get("autor")))
                if len(autores) >= 5:
                    break
        except Exception:
            pass
        return {
            "id_externo": str(mid), "sigla": sigla, "numero": str(m.get("numero")), "ano": str(m.get("ano")),
            "identificacao": m.get("__str__") or f"{sigla} {m.get('numero')}/{m.get('ano')}",
            "ementa": m.get("ementa"), "autor": "; ".join(a for a in autores if a),
            "situacao": s.nome("materia/statustramitacao", t.get("status")),
            "orgao": s.nome("materia/unidadetramitacao", t.get("unidade_tramitacao_destino")),
            "ultima_data": (t.get("data_tramitacao") or "")[:10],
            "ultima_texto": (t.get("texto") or "").strip()[:1500],
            "url": f"{s.base}/materia/{mid}",
            "em_tramitacao": 1 if m.get("em_tramitacao", True) else 0,
        }
    yield from em_paralelo(detalhar, list(ultimas.items()), workers=4)


def _encadear(primeiros, resto):
    yield from primeiros
    yield from resto


# --------------------------------------------------------------------------- Diário Oficial de Manaus

class _ListaDom(HTMLParser):
    """Lê a tabela de edições (1ª coluna: data; 2ª: título; link do PDF) e o link "próxima"."""

    def __init__(self):
        super().__init__()
        self.linhas: list[dict] = []
        self.proxima: str | None = None
        self._linha: dict | None = None
        self._pilha_next: list[str] = []  # elementos abertos a partir do que tem class="next"

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            self._linha = {"celulas": [], "href": None}
        elif tag == "td" and self._linha is not None:
            self._linha["celulas"].append("")
        if self._pilha_next:
            if tag == self._pilha_next[0]:
                self._pilha_next.append(tag)
        elif "next" in (a.get("class") or "").split():
            self._pilha_next = [tag]
        if tag == "a" and a.get("href"):
            if self._linha is not None:
                self._linha["href"] = self._linha["href"] or a["href"]
            elif self._pilha_next:
                self.proxima = self.proxima or a["href"]

    def handle_data(self, data):
        if self._linha and self._linha["celulas"]:
            self._linha["celulas"][-1] += data

    def handle_endtag(self, tag):
        if tag == "tr" and self._linha is not None:
            self.linhas.append(self._linha)
            self._linha = None
        if self._pilha_next and tag == self._pilha_next[0]:
            self._pilha_next.pop()


def _numero_dom(titulo: str, ano: int) -> str:
    m = re.search(rf"Edi[çc][ãa]o\s+(?:n?[º°.]*\s*)?(\d+)|dom{ano}(\d{{4}})(?!\d)|dom\s*(\d{{4}})(?!\d)|^\s*(\d+)\s",
                  titulo, re.I)
    return next((g for g in m.groups() if g), "") if m else ""


def fonte_dom(cfg: dict, desde: date, ate: date):
    """Edições do Diário Oficial do Município. O site não tem API: lê a lista pública, da mais nova à mais antiga."""
    # edições podem entrar no site dias depois da data que trazem: relê sempre os últimos dias
    desde = min(desde, ate - timedelta(days=cfg.get("dias_releitura", 7)))
    url, vistas = cfg["base"], set()
    host = urllib.parse.urlparse(url).hostname
    limite, lidas = cfg.get("max_materias_por_execucao", 300), 0
    while url and url not in vistas:
        vistas.add(url)
        pagina = _ListaDom()
        pagina.feed(http_html(url))
        pagina.close()
        reconhecidas = 0
        for ln in pagina.linhas:
            cel = [" ".join(c.split()) for c in ln["celulas"]]
            m = re.search(r"(\d{2})/(\d{2})/(\d{4})", cel[0]) if cel else None
            link = urllib.parse.urljoin(url, (ln["href"] or "").strip())
            if not m or not ln["href"] or not link.startswith(("http://", "https://")):
                continue
            reconhecidas += 1
            dia = date(int(m[3]), int(m[2]), int(m[1]))
            if dia < desde:
                return
            titulo = cel[1] if len(cel) > 1 else ""
            num = _numero_dom(titulo, dia.year)
            extra = bool(re.search(r"eex|ext", titulo, re.I))
            yield {
                "id_externo": link, "sigla": "DOM", "numero": num, "ano": str(dia.year),
                "identificacao": f"DOM {num or dia.strftime('%d/%m/%Y')}" + (" (extra)" if extra else ""),
                "ementa": titulo or f"Edição de {dia:%d/%m/%Y}", "autor": "Prefeitura",
                "situacao": "Publicado", "orgao": "Poder Executivo", "ultima_data": dia.isoformat(),
                "ultima_texto": "", "url": link, "em_tramitacao": 0,
            }
            lidas += 1
            if lidas >= limite:
                return
        if not reconhecidas:  # não confundir "página mudou" com "nada publicado"
            raise RuntimeError(f"nenhuma edição reconhecida em {url}; o site pode ter mudado de formato")
        url = urllib.parse.urljoin(url, pagina.proxima) if pagina.proxima else None
        if url and urllib.parse.urlparse(url).hostname != host:
            return


ADAPTADORES = {"camara": fonte_camara, "senado": fonte_senado, "sapl": fonte_sapl, "dom": fonte_dom}


# --------------------------------------------------------------------------- Rodada

def rodada(cfg: dict, so_fontes: list[str] | None = None) -> list[dict]:
    con = abrir_db()
    marca = agora().isoformat(timespec="seconds")
    hoje = agora().date()
    novidades = []
    for chave, fcfg in cfg["fontes"].items():
        if not fcfg.get("ativo", True) or (so_fontes and chave not in so_fontes):
            continue
        est = con.execute("SELECT * FROM estado WHERE fonte=?", (chave,)).fetchone()
        if est and est["ultimo_ok"]:
            desde = date.fromisoformat(est["ultimo_ok"][:10]) - timedelta(days=1)  # sobreposição de segurança
        else:
            desde = hoje - timedelta(days=cfg.get("janela_inicial_dias", 7))
        adaptador = ADAPTADORES[fcfg.get("tipo_api", chave)]
        log(f"{fcfg['nome']}: consultando tramitações de {desde} a {hoje}…")
        cont = {"nova": 0, "tramitou": 0, "lidas": 0}
        erro = None
        try:
            for m in adaptador(fcfg, desde, hoje):
                cont["lidas"] += 1
                tipo = salvar(con, chave, m, cfg.get("palavras_chave", []), marca)
                if tipo:
                    cont[tipo] += 1
                    novidades.append({"casa": fcfg["nome"], "evento": tipo, **m})
                if cont["lidas"] % 50 == 0:
                    con.commit()
        except Exception as e:  # uma casa fora do ar não derruba as outras
            erro = f"{type(e).__name__}: {e}"
            log(f"  ERRO em {fcfg['nome']}: {erro}")
            traceback.print_exc(limit=2)
        con.execute("INSERT INTO estado (fonte,ultima_execucao,ultimo_ok,ultimo_erro) VALUES (?,?,?,?) "
                    "ON CONFLICT(fonte) DO UPDATE SET ultima_execucao=excluded.ultima_execucao, "
                    "ultimo_ok=COALESCE(excluded.ultimo_ok, estado.ultimo_ok), ultimo_erro=excluded.ultimo_erro",
                    (chave, marca, None if erro else marca, erro))
        con.commit()
        log(f"  {cont['lidas']} lidas · {cont['nova']} novas · {cont['tramitou']} com nova tramitação")
    gerar_saidas(con, cfg, novidades, marca)
    notificar(novidades)
    con.close()
    return novidades


def notificar(novidades: list[dict]) -> None:
    """Se PONTE_WEBHOOK estiver definido, envia as novidades (JSON) por POST."""
    url = os.environ.get("PONTE_WEBHOOK")
    if not url or not novidades:
        return
    corpo = json.dumps({"total": len(novidades), "novidades": novidades[:200]}, ensure_ascii=False).encode()
    try:
        req = urllib.request.Request(url, data=corpo, headers={"Content-Type": "application/json", "User-Agent": UA})
        urllib.request.urlopen(req, timeout=30).read()
        log(f"Webhook avisado ({len(novidades)} novidades).")
    except Exception as e:
        log(f"Falha ao avisar webhook: {e}")


# --------------------------------------------------------------------------- Saídas

def gerar_saidas(con, cfg: dict, novidades: list[dict], marca: str) -> None:
    os.makedirs(SAIDA, exist_ok=True)
    nomes = {k: v["nome"] for k, v in cfg["fontes"].items()}
    with open(os.path.join(SAIDA, "novidades.json"), "w", encoding="utf-8") as f:
        json.dump({"gerado_em": marca, "total": len(novidades), "novidades": novidades}, f, ensure_ascii=False, indent=1)
    linhas = con.execute("SELECT * FROM materias ORDER BY ultima_data DESC, atualizado_em DESC").fetchall()
    with open(os.path.join(SAIDA, "materias.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["casa", "identificacao", "ementa", "autor", "situacao", "orgao", "ultima_data",
                    "ultima_tramitacao", "destaque", "link"])
        for r in linhas:
            w.writerow([nomes.get(r["casa"], r["casa"]), r["identificacao"], r["ementa"], r["autor"], r["situacao"],
                        r["orgao"], r["ultima_data"], r["ultima_texto"], "sim" if r["destaque"] else "", r["url"]])
    estados = con.execute("SELECT * FROM estado").fetchall()
    eventos = con.execute("SELECT e.*, m.identificacao, m.url FROM eventos e LEFT JOIN materias m "
                          "ON m.casa=e.casa AND m.id_externo=e.id_externo ORDER BY e.id DESC LIMIT 300").fetchall()
    with open(os.path.join(SAIDA, "painel.html"), "w", encoding="utf-8") as f:
        f.write(painel_html(linhas, eventos, estados, nomes, marca))
    log(f"Painel atualizado: {os.path.join(SAIDA, 'painel.html')}")


def painel_html(linhas, eventos, estados, nomes, marca) -> str:
    e = lambda x: html.escape(str(x or ""))
    cards = []
    for k, nome in nomes.items():
        st = next((s for s in estados if s["fonte"] == k), None)
        total = sum(1 for r in linhas if r["casa"] == k)
        ok = st and not st["ultimo_erro"]
        quando = (st["ultimo_ok"] or "nunca")[:16].replace("T", " ") if st else "nunca"
        cards.append(f'<div class="card {"ok" if ok else "err"}"><b>{e(nome)}</b><span class="n">{total}</span>'
                     f'<small>{"edições acompanhadas" if k == "dom" else "matérias acompanhadas"}</small><small>última consulta ok: {e(quando)}</small>'
                     + (f'<small class="erro">{e(st["ultimo_erro"])[:160]}</small>' if st and st["ultimo_erro"] else "")
                     + "</div>")
    tr = []
    for r in linhas:
        tr.append(f'<tr data-casa="{e(r["casa"])}" class="{"dest" if r["destaque"] else ""}">'
                  f'<td>{e(nomes.get(r["casa"], r["casa"]))}</td>'
                  f'<td><a href="{e(r["url"])}" target="_blank" rel="noopener">{e(r["identificacao"])}</a></td>'
                  f'<td>{e(r["ementa"])}<div class="aut">{e(r["autor"])}</div></td>'
                  f'<td><b>{e(r["situacao"])}</b><div class="aut">{e(r["orgao"])}</div>'
                  f'<div class="tram">{e(r["ultima_texto"])[:400]}</div></td>'
                  f'<td class="dt">{e(r["ultima_data"])}</td></tr>')
    ev = "".join(f'<li><span class="tag {e(x["tipo"])}">{"nova" if x["tipo"] == "nova" else "tramitou"}</span> '
                 f'<b>{e(nomes.get(x["casa"], x["casa"]))}</b> · <a href="{e(x["url"])}" target="_blank" rel="noopener">'
                 f'{e(x["identificacao"])}</a> — {e(x["descricao"])[:220]} <small>({e(x["registrado_em"])[:16].replace("T", " ")})</small></li>'
                 for x in eventos)
    opts = "".join(f'<option value="{e(k)}">{e(v)}</option>' for k, v in nomes.items())
    return f"""<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Ponte Legislativa — matérias em tramitação</title>
<meta name="claude:search" content="Painel de acompanhamento de matérias legislativas em tramitação na Câmara dos Deputados, Senado Federal, Câmara Municipal de Manaus e Assembleia Legislativa do Amazonas, e das edições do Diário Oficial do Município de Manaus. Mostra cartões por casa, uma tabela pesquisável com ementa, autoria, situação e última tramitação, e uma lista dos eventos mais recentes. Também conhecido como monitor legislativo ou radar de proposições.">
<style>
:root{{--bg:#f6f7f9;--fg:#1d2433;--mut:#667085;--line:#e3e6ea;--acc:#0b6e4f;--err:#b42318;--hl:#fff6d6}}
@media(prefers-color-scheme:dark){{:root{{--bg:#12151b;--fg:#e6e8ec;--mut:#98a2b3;--line:#2a2f3a;--acc:#4fc79a;--err:#f97066;--hl:#3a3418}}}}
*{{box-sizing:border-box}}body{{margin:0;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--fg)}}
header{{padding:20px 24px 8px}}h1{{margin:0;font-size:20px}}header p{{margin:4px 0 0;color:var(--mut)}}
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;padding:12px 24px}}
.card{{background:color-mix(in srgb,var(--bg) 70%,#fff 30%);border:1px solid var(--line);border-left:4px solid var(--acc);border-radius:8px;padding:12px;display:flex;flex-direction:column;gap:2px}}
.card.err{{border-left-color:var(--err)}}.card .n{{font-size:26px;font-weight:700;font-variant-numeric:tabular-nums}}.card small{{color:var(--mut)}}.card .erro{{color:var(--err)}}
.bar{{display:flex;gap:8px;flex-wrap:wrap;padding:4px 24px 12px}}input,select{{font:inherit;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:transparent;color:inherit}}input{{flex:1;min-width:220px}}input[type=checkbox]{{flex:0;min-width:0}}label{{display:flex;align-items:center;gap:6px}}
main{{display:grid;grid-template-columns:minmax(0,3fr) minmax(260px,1fr);gap:16px;padding:0 24px 24px}}@media(max-width:1000px){{main{{grid-template-columns:1fr}}}}
table{{width:100%;border-collapse:collapse;font-size:13px}}th,td{{text-align:left;vertical-align:top;padding:8px;border-bottom:1px solid var(--line)}}th{{position:sticky;top:0;background:var(--bg);font-size:12px;color:var(--mut)}}
tr.dest td{{background:var(--hl)}}.aut{{color:var(--mut);font-size:12px}}.tram{{font-size:12px;margin-top:3px}}.dt{{white-space:nowrap;font-variant-numeric:tabular-nums}}
a{{color:var(--acc)}}aside h2{{font-size:15px;margin:8px 0}}aside ul{{list-style:none;padding:0;margin:0;font-size:12.5px}}aside li{{padding:7px 0;border-bottom:1px solid var(--line)}}
.tag{{font-size:11px;padding:1px 6px;border-radius:9px;background:var(--line)}}.tag.nova{{background:var(--acc);color:#fff}}
</style></head><body>
<header><h1>Ponte Legislativa — matérias em tramitação</h1>
<p>Câmara dos Deputados · Senado Federal · Câmara Municipal de Manaus · Assembleia Legislativa do Amazonas · Diário Oficial de Manaus — atualizado em {e(marca[:16].replace("T", " "))} (horário de Manaus). Linhas em destaque contêm palavras-chave monitoradas.</p></header>
<section class="cards">{"".join(cards)}</section>
<div class="bar"><input id="q" placeholder="Buscar por número, ementa, autor, situação…"><select id="casa"><option value="">Todas as casas</option>{opts}</select>
<label><input type="checkbox" id="so"> só destaques</label></div>
<main><div><table><thead><tr><th>Casa</th><th>Matéria</th><th>Ementa / autoria</th><th>Situação / última tramitação</th><th>Data</th></tr></thead>
<tbody id="tb">{"".join(tr)}</tbody></table></div>
<aside><h2>Últimos eventos</h2><ul>{ev or "<li>Nenhum evento ainda.</li>"}</ul></aside></main>
<script>
const q=document.getElementById('q'),c=document.getElementById('casa'),so=document.getElementById('so');
function f(){{const t=q.value.toLowerCase();for(const r of document.querySelectorAll('#tb tr')){{
r.style.display=(!t||r.textContent.toLowerCase().includes(t))&&(!c.value||r.dataset.casa===c.value)&&(!so.checked||r.classList.contains('dest'))?'':'none'}}}}
q.oninput=c.onchange=so.onchange=f;
</script></body></html>"""


# --------------------------------------------------------------------------- CLI

def main() -> int:
    ap = argparse.ArgumentParser(description="Monitor de matérias legislativas em tramitação")
    ap.add_argument("--config", default=os.path.join(RAIZ, "config.json"))
    ap.add_argument("--loop", type=int, metavar="MIN", help="repetir para sempre a cada MIN minutos")
    ap.add_argument("--fontes", nargs="*", help="limitar a estas fontes (camara senado cmm aleam dom)")
    ap.add_argument("--painel", action="store_true", help="só regenerar painel/CSV a partir do banco")
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as f:
        cfg = json.load(f)
    if a.painel:
        con = abrir_db()
        gerar_saidas(con, cfg, [], agora().isoformat(timespec="seconds"))
        return 0
    while True:
        nov = rodada(cfg, a.fontes)
        log(f"Rodada concluída: {len(nov)} novidades.")
        if not a.loop:
            return 0
        log(f"Próxima consulta em {a.loop} min.")
        time.sleep(a.loop * 60)


if __name__ == "__main__":
    sys.exit(main())
