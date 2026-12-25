#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cliente das Tábuas de Maré do CHM / Marinha do Brasil.

O que ele faz:
  * Descobre dinamicamente o ano mais recente publicado (lendo a página
    "Dados Maregráficos e Fluviométricos" do CHM e conferindo o título de
    cada página anual de tábuas de maré).
  * Percorre TODAS as páginas da listagem daquele ano e devolve todos os
    portos/estações do litoral brasileiro: número, nome, estado, UF,
    latitude/longitude e URL do PDF.
  * Baixa o PDF de cada porto/estação.

O site fica atrás de uma verificação (Cloudflare) que bloqueia clientes HTTP
comuns. Por isso o cliente abre o Chrome/Edge instalado na máquina em um
perfil próprio (janela visível, sem automação "headless"), resolve a
verificação uma única vez e reaproveita a sessão para buscar as páginas.
Os PDFs são baixados em seguida por HTTP normal (sem navegador).

Dependência Python única: websocket-client   ->   pip install websocket-client

Exemplos:
  python marinha_tabuas_mare.py list
  python marinha_tabuas_mare.py list --json
  python marinha_tabuas_mare.py list --year 2026 --all
  python marinha_tabuas_mare.py download -o tabuas_mare
  python marinha_tabuas_mare.py download -o tabuas_mare --uf RN
  python marinha_tabuas_mare.py download -o tabuas_mare --year 2027 --workers 6
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import websocket
except ImportError:  # pragma: no cover
    websocket = None

BASE_URL = "https://www.marinha.mil.br"
INDEX_URL = BASE_URL + "/chm/dados-do-segnav/dados-de-mare-mapa"
# Páginas anuais já vistas no site (usadas só como reforço se o índice falhar;
# os links reais são lidos dinamicamente da página do índice).
FALLBACK_PATHS = ["/chm/tabuas-de-mare"] + [f"/chm/tabuas-de-mare-{n}" for n in range(1, 13)]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

STATE_UF = {
    "Acre": "AC", "Alagoas": "AL", "Amapá": "AP", "Amazonas": "AM", "Bahia": "BA",
    "Ceará": "CE", "Distrito Federal": "DF", "Espírito Santo": "ES", "Goiás": "GO",
    "Maranhão": "MA", "Mato Grosso": "MT", "Mato Grosso do Sul": "MS", "Minas Gerais": "MG",
    "Pará": "PA", "Paraíba": "PB", "Paraná": "PR", "Pernambuco": "PE", "Piauí": "PI",
    "Rio de Janeiro": "RJ", "Rio Grande do Norte": "RN", "Rio Grande do Sul": "RS",
    "Rondônia": "RO", "Roraima": "RR", "Santa Catarina": "SC", "São Paulo": "SP",
    "Sergipe": "SE", "Tocantins": "TO",
}


def _norm(text: str) -> str:
    """Minúsculas sem acentos, para comparações tolerantes."""
    text = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in text if unicodedata.category(c) != "Mn").strip().lower()


_STATE_BY_KEY = {_norm(name): name for name in STATE_UF}

# --------------------------------------------------------------------------- #
# Navegador (Chrome/Edge via CDP) - resolve a verificação do site e busca HTML
# --------------------------------------------------------------------------- #

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _default_profile_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".cache")
    return Path(base) / "marinha_tabuas_mare" / "chrome-profile"


def find_browser() -> str:
    env = os.environ.get("CHROME_PATH")
    candidates = [env] if env else []
    candidates += [
        shutil.which("chrome"), shutil.which("google-chrome"), shutil.which("google-chrome-stable"),
        shutil.which("chromium"), shutil.which("chromium-browser"), shutil.which("msedge"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return str(candidate)
    raise RuntimeError("Chrome/Edge não encontrado. Defina a variável CHROME_PATH.")


_JS_FETCH_LISTING = r"""
(async () => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const clean1 = s => (s || '').trim();
  const r = await fetch(%s, {credentials: 'include'});
  const t = await r.text();
  const doc = new DOMParser().parseFromString(t, 'text/html');
  const rows = [];
  for (const tb of doc.querySelectorAll('table')) {
    const cap = clean1(tb.caption ? tb.caption.textContent : '');
    for (const tr of tb.querySelectorAll('tbody tr')) {
      const tds = [...tr.querySelectorAll('td')].map(td => clean(td.textContent));
      if (!tds.length) continue;
      const a = tr.querySelector('a[href*="dados_de_mare"]') || tr.querySelector('a[href*=".pdf"]');
      rows.push({state: cap, cols: tds, pdf: a ? a.getAttribute('href') : null});
    }
  }
  return {status: r.status, title: doc.title || '', rows};
})()
"""

_JS_FETCH_LINKS = r"""
(async () => {
  const r = await fetch(%s, {credentials: 'include'});
  const t = await r.text();
  const doc = new DOMParser().parseFromString(t, 'text/html');
  return {status: r.status, title: doc.title || '',
          links: [...doc.querySelectorAll('a[href]')].map(a => a.getAttribute('href'))};
})()
"""

# Extrai as linhas da página que já está aberta no navegador (fallback quando
# o fetch() interno recebe 403 e é preciso navegar de fato até a listagem).
_JS_DOM_LISTING = r"""
(() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const clean1 = s => (s || '').trim();
  const rows = [];
  for (const tb of document.querySelectorAll('table')) {
    const cap = clean1(tb.caption ? tb.caption.textContent : '');
    for (const tr of tb.querySelectorAll('tbody tr')) {
      const tds = [...tr.querySelectorAll('td')].map(td => clean(td.textContent));
      if (!tds.length) continue;
      const a = tr.querySelector('a[href*="dados_de_mare"]') || tr.querySelector('a[href*=".pdf"]');
      rows.push({state: cap, cols: tds, pdf: a ? a.getAttribute('href') : null});
    }
  }
  return {status: 200, title: document.title || '', rows};
})()
"""


class ChromeBrowser:
    """Sessão controlada via Chrome DevTools Protocol (CDP)."""

    def __init__(self, profile_dir: str | None = None, verbose: bool = False):
        self.profile_dir = Path(profile_dir) if profile_dir else _default_profile_dir()
        self.verbose = verbose
        self.proc: subprocess.Popen | None = None
        self.ws = None
        self.port = 0
        self._msg_id = 0
        self._anchor_url = None

    # -- ciclo de vida ------------------------------------------------------
    def __enter__(self):
        try:
            self._start()
        except Exception:
            self.close()
            raise
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        if self.ws is not None:
            try:
                self._call("Browser.close", timeout=3)
            except Exception:
                pass
            try:
                self.ws.close()
            except Exception:
                pass
            self.ws = None
        if self.proc is not None:
            try:
                self.proc.wait(timeout=5)
            except Exception:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(self.proc.pid)],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                else:
                    self.proc.kill()
            self.proc = None

    def _start(self):
        if websocket is None:
            raise RuntimeError("Instale a dependência: pip install websocket-client")
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.port = _free_port()
        args = [
            find_browser(),
            f"--user-data-dir={self.profile_dir}",
            f"--remote-debugging-port={self.port}",
            "--remote-allow-origins=*",
            "--no-first-run", "--no-default-browser-check",
            "--window-size=1280,900", "--lang=pt-BR",
        ]
        # Em contêineres/CI (ex.: GitHub Actions) o sandbox do Chrome costuma
        # falhar; basta definir CHROME_NO_SANDBOX=1 no ambiente.
        if os.environ.get("CHROME_NO_SANDBOX") == "1":
            args.append("--no-sandbox")
        args.append(INDEX_URL)
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        # Importante: a URL inicial é aberta pelo próprio Chrome, SEM CDP
        # conectado. A verificação do site passa nesse estado; só depois de
        # carregada é que anexamos o DevTools para ler as páginas.
        ws_url = None
        deadline = time.time() + 120
        last_title = ""
        while time.time() < deadline and ws_url is None:
            time.sleep(1.0)
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=3) as r:
                    tabs = json.load(r)
            except Exception:
                continue
            for tab in tabs:
                if tab.get("type") != "page":
                    continue
                title = tab.get("title") or ""
                url = tab.get("url") or ""
                last_title = title
                if "marinha.mil.br" in url and tab.get("webSocketDebuggerUrl") and \
                        not re.search(r"just a moment|um momento|verifica", title, re.I) and \
                        "localhost" not in url and url.startswith("http"):
                    ws_url = tab["webSocketDebuggerUrl"]
                    break
        if not ws_url:
            raise RuntimeError(
                "O site não liberou o acesso (verificação do Cloudflare não concluída). "
                f"Último título da janela: {last_title!r}"
            )
        self.ws = websocket.create_connection(ws_url, timeout=120, suppress_origin=True)
        self._call("Page.enable")
        self._call("Runtime.enable")
        # aguarda o documento terminar de carregar
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                info = self.evaluate(
                    "({ready: document.readyState, len: document.body ? document.body.innerText.length : 0})"
                )
                if isinstance(info, dict) and info.get("ready") == "complete" and info.get("len", 0) > 200:
                    break
            except Exception:
                pass
            time.sleep(0.5)

    # -- CDP ----------------------------------------------------------------
    def _call(self, method: str, params: dict | None = None, timeout: float | None = None):
        self._msg_id += 1
        mid = self._msg_id
        if timeout is not None:
            old = self.ws.gettimeout()
            self.ws.settimeout(timeout)
        try:
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            while True:
                msg = json.loads(self.ws.recv())
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method}: {msg['error']}")
                    return msg.get("result", {})
        finally:
            if timeout is not None:
                self.ws.settimeout(old)

    def evaluate(self, expression: str):
        res = self._call("Runtime.evaluate", {
            "expression": expression,
            "awaitPromise": True,
            "returnByValue": True,
            "userGesture": True,
        })
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            desc = (details.get("exception") or {}).get("description") or details.get("text") or "erro"
            raise RuntimeError(f"Erro de JavaScript: {desc}")
        return res.get("result", {}).get("value")

    def open(self, url: str, timeout: float = 120) -> dict:
        """Navega até a URL e aguarda a verificação do site (se houver) passar."""
        self._call("Page.navigate", {"url": url})
        deadline = time.time() + timeout
        last = ""
        while time.time() < deadline:
            time.sleep(1.0)
            try:
                info = self.evaluate(
                    "({title: document.title || '', ready: document.readyState,"
                    " url: location.href, text: (document.body ? document.body.innerText.length : 0)})"
                )
            except Exception as exc:  # página em navegação
                last = str(exc)
                continue
            if not isinstance(info, dict):
                continue
            title = info.get("title", "")
            if re.search(r"just a moment|um momento|verifica", title, re.I):
                last = title
                continue
            if info.get("ready") == "complete" and info.get("url", "").startswith("http") and info.get("text", 0) > 200:
                return info
            last = title
        raise RuntimeError(f"A página não carregou a tempo: {url} ({last})")

    def _fetch_js(self, js_template: str, url: str, retries: int = 3):
        expr = js_template % json.dumps(url)
        last_err = None
        for attempt in range(retries):
            try:
                data = self.evaluate(expr)
                if isinstance(data, dict) and data.get("status") == 200:
                    if "just a moment" in (data.get("title") or "").lower():
                        raise RuntimeError("desafio do site ainda ativo")
                    return data
                last_err = f"HTTP {data.get('status') if isinstance(data, dict) else '?'}"
            except Exception as exc:
                last_err = exc
            if attempt in (0, 1):
                # A sessão do Cloudflare pode expirar/negar um fetch isolado:
                # recarrega a página âncora para renová-la antes de tentar de novo.
                try:
                    self.open(self._anchor_url or INDEX_URL, timeout=60)
                except Exception as exc:
                    last_err = exc
            time.sleep(1.2 * (attempt + 1))
        raise RuntimeError(f"Falha ao buscar {url}: {last_err}")

    def fetch_listing(self, url: str) -> dict:
        self._anchor_url = INDEX_URL
        try:
            return self._fetch_js(_JS_FETCH_LISTING, url)
        except Exception as first_err:
            # Último recurso: navega de verdade até a listagem e lê o DOM.
            try:
                self.open(url, timeout=60)
                data = self.evaluate(_JS_DOM_LISTING)
                if isinstance(data, dict) and data.get("rows"):
                    return data
            except Exception:
                pass
            raise first_err

    def fetch_links(self, url: str) -> dict:
        return self._fetch_js(_JS_FETCH_LINKS, url)


# --------------------------------------------------------------------------- #
# Normalização dos dados da listagem
# --------------------------------------------------------------------------- #

def clean_title(text: str) -> str:
    """Remove sufixos de páginas/ano do título (ex.: '- 76 - 78', ' 40 - 42', '- 2026')."""
    text = re.sub(r"\s+", " ", text or "").strip()
    prev = None
    while prev != text:
        prev = text
        text = re.sub(r"\s*-\s*\d+\s*-\s*\d+\s*$", "", text)   # " - 76 - 78"
        text = re.sub(r"\s+\d+\s*-\s*\d+\s*$", "", text)       # " 40 - 42"
        text = re.sub(r"\s*-\s*20\d{2}\s*$", "", text)         # " - 2026"
    return text.strip(" -")


def canonical_state(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if not text:
        return ""
    return _STATE_BY_KEY.get(_norm(text), text.title())


_POINT_RE = re.compile(r"POINT\s*\(\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*\)", re.I)


def parse_point(text: str) -> tuple[float | None, float | None]:
    """Interpreta 'POINT (a b)'. O site já publicou (lon lat) e (lat lon);
    a ordem é deduzida pelos limites geográficos do litoral brasileiro."""
    match = _POINT_RE.search(text or "")
    if not match:
        return None, None
    a, b = float(match.group(1)), float(match.group(2))

    def lat_ok(v: float) -> bool:
        return -36.0 <= v <= 6.0

    def lon_ok(v: float) -> bool:
        return -76.0 <= v <= -32.0

    if lon_ok(a) and lat_ok(b) and not (lat_ok(a) and lon_ok(b)):
        return b, a  # formato (lon, lat) -> devolve (lat, lon)
    return a, b      # formato (lat, lon)


def parse_port(row: dict, base_url: str = BASE_URL) -> dict:
    cols = row.get("cols") or []
    title = cols[0] if len(cols) > 0 else ""
    coords = cols[2] if len(cols) > 2 else ""
    state_col = cols[3] if len(cols) > 3 else ""

    match = re.match(r"^\s*(\d+)\s*-\s*(.*)$", title)
    numero = int(match.group(1)) if match else None
    nome = clean_title(match.group(2) if match else title)

    estado = canonical_state(state_col or row.get("state") or "")
    uf = STATE_UF.get(estado)
    lat, lon = parse_point(coords)

    pdf = row.get("pdf")
    if pdf:
        pdf = urllib.parse.urljoin(base_url, pdf)

    return {
        "numero": numero,
        "nome": nome,
        "estado": estado or None,
        "uf": uf,
        "latitude": lat,
        "longitude": lon,
        "pdf": pdf,
    }


# --------------------------------------------------------------------------- #
# Descoberta do ano e coleta dos portos
# --------------------------------------------------------------------------- #

def _row_key(row: dict):
    cols = row.get("cols") or []
    return (cols[0] if cols else None, row.get("pdf"))


def _log(message: str):
    print(message, file=sys.stderr, flush=True)


def discover_year_pages(browser: ChromeBrowser) -> dict:
    """Devolve {ano: {'url': ..., 'title': ..., 'first_page_rows': [...]}}."""
    paths = set()
    try:
        index = browser.fetch_links(INDEX_URL)
        for href in index.get("links") or []:
            if not href or "tabua" not in href.lower():
                continue
            path = urllib.parse.urlparse(href).path
            if path.startswith("/chm/tabuas-de-mare"):
                paths.add(path)
    except Exception as exc:
        if browser.verbose:
            _log(f"[aviso] não foi possível ler o índice ({exc}); usando candidatos conhecidos.")
    if not paths:
        paths = set(FALLBACK_PATHS)
    else:
        paths.add("/chm/tabuas-de-mare")

    pages = {}
    for path in sorted(paths):
        url = urllib.parse.urljoin(BASE_URL, path)
        try:
            data = browser.fetch_listing(url)
        except Exception:
            continue
        match = re.search(r"buas de Mar\w*\s+(\d{4})", data.get("title") or "", re.I)
        if not match or not data.get("rows"):
            continue
        pages[int(match.group(1))] = {
            "url": url,
            "title": data.get("title"),
            "first_page_rows": data["rows"],
        }
    if not pages:
        raise RuntimeError("Não foi possível descobrir as páginas anuais das tábuas de maré.")
    _log(f"[ok] anos disponíveis: {', '.join(str(y) for y in sorted(pages))}")
    return pages


def collect_ports(browser: ChromeBrowser, year: int | None = None) -> tuple[int, str, list[dict]]:
    """Coleta portos/estações do ano pedido (ou do mais recente disponível)."""
    pages = discover_year_pages(browser)
    if year is None:
        year = max(pages)
    if year not in pages:
        raise RuntimeError(f"Ano {year} não encontrado. Anos disponíveis: {sorted(pages)}")

    info = pages[year]
    all_rows = list(info["first_page_rows"])
    seen = {_row_key(r) for r in all_rows}

    page = 1
    while page < 100:
        data = browser.fetch_listing(f"{info['url']}?page={page}")
        rows = data.get("rows") or []
        new_rows = [r for r in rows if _row_key(r) not in seen]
        # Só considera "continuação" se vierem linhas novas; páginas fora do
        # intervalo repetem a última página e caem aqui.
        if not new_rows or len(new_rows) == len(all_rows):
            break
        seen.update(_row_key(r) for r in new_rows)
        all_rows.extend(new_rows)
        page += 1

    _log(f"[ok] tábuas de maré {year}: {len(all_rows)} entradas em {info['url']}")
    ports = [parse_port(row) for row in all_rows]
    ports = [p for p in ports if p["nome"]]
    return year, info["url"], ports


def fetch_ports(year: int | None = None, include_antarctica: bool = False,
                profile_dir: str | None = None, verbose: bool = False) -> dict:
    """Função de alto nível: devolve o payload pronto (ano, fonte, portos)."""
    _log("[..] abrindo o navegador (se aparecer uma verificação do site, aguarde alguns segundos)")
    with ChromeBrowser(profile_dir=profile_dir, verbose=verbose) as browser:
        resolved_year, source_url, ports = collect_ports(browser, year)
    selected = [p for p in ports if include_antarctica or p["uf"]]
    selected.sort(key=lambda p: (p["numero"] is None, p["numero"] or 0))
    return {
        "ano": resolved_year,
        "fonte": source_url,
        "total": len(selected),
        "portos": selected,
    }


# --------------------------------------------------------------------------- #
# Download dos PDFs (HTTP direto, com fallback para assets.marinha.mil.br)
# --------------------------------------------------------------------------- #

def _http_get(url: str, timeout: float = 90) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/pdf,*/*;q=0.8",
        "Accept-Language": "pt-BR,pt;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def safe_pdf_name(port: dict, year: int) -> str:
    uf = port.get("uf") or "SEM-UF"
    numero = port.get("numero")
    prefix = f"{numero:02d}" if isinstance(numero, int) else "00"
    name = f"{prefix} - {port.get('nome', 'porto')} ({uf}) - {year}.pdf"
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name


def download_pdf(url: str, dest: Path, force: bool = False) -> tuple[Path, str]:
    dest = Path(dest)
    if dest.exists() and dest.stat().st_size > 1000 and not force:
        return dest, "já existia"
    candidates = [url]
    if "://www.marinha.mil.br/" in url:
        candidates.append(url.replace("://www.marinha.mil.br/", "://assets.marinha.mil.br/"))
    last_err = None
    for attempt in range(3):
        for cand in candidates:
            try:
                data = _http_get(cand)
                if not data.startswith(b"%PDF"):
                    raise RuntimeError("resposta não é um PDF")
                tmp = dest.with_name(dest.name + ".part")
                tmp.write_bytes(data)
                os.replace(tmp, dest)
                return dest, f"{len(data)} bytes"
            except Exception as exc:
                last_err = exc
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"falha ao baixar {url}: {last_err}")


def download_ports(ports: list[dict], year: int, out_dir: Path, workers: int = 4,
                   force: bool = False) -> tuple[int, int]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    done = failed = 0

    def task(port: dict):
        if not port.get("pdf"):
            raise RuntimeError("porto sem URL de PDF")
        return download_pdf(port["pdf"], out_dir / safe_pdf_name(port, year), force=force)

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(task, p): p for p in ports}
        total = len(futures)
        for i, future in enumerate(as_completed(futures), 1):
            port = futures[future]
            label = f"{port.get('numero')} {port.get('nome')}"
            try:
                _, info = future.result()
                done += 1
                print(f"[{i}/{total}] OK  {label} ({info})", flush=True)
            except Exception as exc:
                failed += 1
                print(f"[{i}/{total}] ERRO {label}: {exc}", flush=True)
    return done, failed


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _configure_stdout():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _filter_ports(payload: dict, uf: str | None) -> dict:
    if not uf:
        return payload
    uf = uf.strip().upper()
    ports = [p for p in payload["portos"] if (p.get("uf") or "").upper() == uf]
    out = dict(payload)
    out["portos"] = ports
    out["total"] = len(ports)
    return out


def _print_table(payload: dict):
    print(f"Tábuas de Maré {payload['ano']} — {payload['total']} portos/estações")
    print(f"Fonte: {payload['fonte']}")
    print()
    print(f"{'Nº':>3}  {'UF':<2}  {'NOME':<58} {'LAT':>8} {'LON':>9}")
    print("-" * 88)
    for port in payload["portos"]:
        nome = port["nome"][:58]
        uf = port.get("uf") or "--"
        lat = f"{port['latitude']:.2f}" if port.get("latitude") is not None else "-"
        lon = f"{port['longitude']:.2f}" if port.get("longitude") is not None else "-"
        numero = f"{port['numero']:>3}" if port.get("numero") is not None else "  ?"
        print(f"{numero}  {uf:<2}  {nome:<58} {lat:>8} {lon:>9}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="marinha_tabuas_mare.py",
        description="Lista portos/estações das Tábuas de Maré (CHM/Marinha) e baixa os PDFs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exemplos:\n"
            "  python marinha_tabuas_mare.py list\n"
            "  python marinha_tabuas_mare.py list --json\n"
            "  python marinha_tabuas_mare.py download -o tabuas_mare --uf RN\n"
        ),
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--year", type=int, default=None, help="ano específico (padrão: o mais recente disponível)")
    common.add_argument("--all", action="store_true", help="inclui a estação antártica (entrada sem UF)")
    common.add_argument("--profile", default=None, help="pasta do perfil do Chrome usado na sessão")

    p_list = sub.add_parser("list", parents=[common], help="lista os portos/estações (nome, estado, UF, coordenadas, PDF)")
    p_list.add_argument("--json", action="store_true", help="imprime JSON (ano, fonte, total, portos)")

    p_dl = sub.add_parser("download", parents=[common], help="baixa o PDF de cada porto/estação")
    p_dl.add_argument("-o", "--out", default=None, help="pasta de destino (padrão: tabuas_mare_<ano>)")
    p_dl.add_argument("--uf", default=None, help="baixa somente os portos de uma UF (ex.: RN, SP)")
    p_dl.add_argument("--workers", type=int, default=4, help="downloads em paralelo (padrão: 4)")
    p_dl.add_argument("--force", action="store_true", help="baixa de novo mesmo se o PDF já existir")
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)

    profile = getattr(args, "profile", None)
    payload = fetch_ports(year=args.year, include_antarctica=args.all, profile_dir=profile, verbose=True)
    payload = _filter_ports(payload, getattr(args, "uf", None))

    if args.cmd == "list":
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print_table(payload)
        return 0

    out_dir = Path(args.out) if args.out else Path(f"tabuas_mare_{payload['ano']}")
    ports = payload["portos"]
    if not ports:
        print("Nenhum porto encontrado com os filtros informados.", file=sys.stderr)
        return 1
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "portos.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Baixando {len(ports)} PDFs de {payload['ano']} para {out_dir.resolve()} ...", flush=True)
    done, failed = download_ports(ports, payload["ano"], out_dir, workers=args.workers, force=args.force)
    print(f"Concluído: {done} OK, {failed} falha(s). Lista salva em {out_dir / 'portos.json'}")
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
