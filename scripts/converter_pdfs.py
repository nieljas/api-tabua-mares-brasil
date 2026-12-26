#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Converte os PDFs das Tábuas de Maré do CHM/Marinha em JSON leve para o app.

Entrada:
  uma ou mais pastas com os PDFs baixados por ``marinha_tabuas_mare.py`` e o
  ``portos.json`` gerado junto (o script também aceita uma pasta só com PDFs,
  extraindo número/nome/UF/ano do nome dos arquivos e as coordenadas do próprio PDF).

Janela móvel de 2 anos:
  são aproveitados apenas os anos ``--ano-atual`` (padrão: ano corrente) e
  ``ano_atual + 1``; PDFs de anos anteriores são descartados. Quando o mesmo
  porto aparece em mais de uma pasta/ano, os dias são mesclados no mesmo JSON,
  ordenados por data e sem duplicatas.

Saída (padrão: pasta ``dados``):
  dados/portos.json          índice com os portos convertidos
  dados/portos/<slug>.json   um arquivo por porto (cabeçalho + dias + marés)

Cada JSON de porto (e o índice) traz ``ano`` = maior ano disponível e
``anos_disponiveis`` = lista ordenada dos anos presentes.

Regra de validação: cada PDF precisa produzir pelo menos ``--min-dias``
(padrão: 300) dias válidos para o respectivo ano.

Uso:
  python scripts/converter_pdfs.py <pasta_dos_pdfs>
  python scripts/converter_pdfs.py <pasta_2026> <pasta_2027> -o dados
  python scripts/converter_pdfs.py C:\\...\\dl_2026 C:\\...\\dl_2027 -o dados --ano-atual 2026

Dependência: pdfplumber  ->  pip install -r requirements.txt
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import os
import re
import shutil
import sys
import unicodedata
from collections import Counter
from datetime import date
from pathlib import Path

try:
    import pdfplumber
except ImportError:  # pragma: no cover
    pdfplumber = None

MIN_VALID_DAYS = 300

MESES = [
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
]
MESES_IDX = {i + 1: m for i, m in enumerate(MESES)}

UF_ESTADO = {
    "AC": "Acre", "AL": "Alagoas", "AP": "Amapá", "AM": "Amazonas", "BA": "Bahia",
    "CE": "Ceará", "DF": "Distrito Federal", "ES": "Espírito Santo", "GO": "Goiás",
    "MA": "Maranhão", "MT": "Mato Grosso", "MS": "Mato Grosso do Sul", "MG": "Minas Gerais",
    "PA": "Pará", "PB": "Paraíba", "PR": "Paraná", "PE": "Pernambuco", "PI": "Piauí",
    "RJ": "Rio de Janeiro", "RN": "Rio Grande do Norte", "RS": "Rio Grande do Sul",
    "RO": "Rondônia", "RR": "Roraima", "SC": "Santa Catarina", "SP": "São Paulo",
    "SE": "Sergipe", "TO": "Tocantins",
}

# --------------------------------------------------------------------------- #
# Utilidades de texto
# --------------------------------------------------------------------------- #


def _norm(text: str) -> str:
    """Minúsculas, sem acentos e sem espaços nas pontas."""
    text = unicodedata.normalize("NFD", text or "")
    return "".join(c for c in text if unicodedata.category(c) != "Mn").strip().lower()


_MES_IDX = {_norm(m): i + 1 for i, m in enumerate(MESES)}
_RE_WEEKDAY = re.compile(r"(SEG|TER|QUA|QUI|SEX|SAB|DOM)")
_RE_DAY = re.compile(r"\d{1,2}")
_RE_TIME = re.compile(r"\d{4}")
_RE_HEIGHT = re.compile(r"-?\d+[.,]\d+")
_RE_HORA = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_RE_DATA = re.compile(r"(\d{2})/(\d{2})/(\d{4})")


def _slugify(text: str) -> str:
    text = (text or "").replace("º", "o").replace("°", "")
    text = _norm(text)
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "porto"


def _expand_abreviacoes(text: str) -> str:
    text = re.sub(r"\bR\.", "Rio", text)
    text = re.sub(r"\bTERM\b", "Terminal", text)
    return text


def base_slug(port: dict) -> str:
    """Slug curto e legível: 'PORTO DE NATAL - COMANDO...' (RN) -> 'natal-rn'."""
    nome = port.get("nome") or "porto"
    base = nome.split(" - ")[0].strip()
    base = _expand_abreviacoes(base)
    base = re.sub(r"^PORTO\s+(?:DE|DO|DA)\s+", "", base, flags=re.I)
    return f"{_slugify(base)}-{(port.get('uf') or 'br').lower()}"


def full_slug(port: dict) -> str:
    nome = _expand_abreviacoes(port.get("nome") or "porto")
    return f"{_slugify(nome)}-{(port.get('uf') or 'br').lower()}"


def build_slugs(ports: list[dict]) -> dict:
    """Gera slugs únicos; em caso de colisão usa o nome completo do porto."""
    bases = {id(p): base_slug(p) for p in ports}
    contagem = Counter(bases.values())
    usados: set[str] = set()
    slugs: dict[int, str] = {}
    for port in ports:
        base = bases[id(port)]
        cand = base if contagem[base] == 1 else full_slug(port)
        if cand in usados:
            n = 2
            while f"{cand}-{n}" in usados:
                n += 1
            cand = f"{cand}-{n}"
        usados.add(cand)
        slugs[id(port)] = cand
    return slugs


# --------------------------------------------------------------------------- #
# Leitura dos PDFs - cabeçalho
# --------------------------------------------------------------------------- #

_RE_LAT = re.compile(r"Latitude\s+(\d{1,2})\s*[°º]\s*(\d{1,2})\s*'?\s*(?:\.(\d+))?\s*([NS])", re.I)
_RE_LON = re.compile(r"Longitude\s+(\d{1,3})\s*[°º]\s*(\d{1,2})\s*'?\s*(?:\.(\d+))?\s*([EW])", re.I)
_RE_FUSO = re.compile(r"Fuso\s+(?:UTC\s*)?([+-]?\d+(?:[.,]\d+)?)\s*horas", re.I)
_RE_NIVEL = re.compile(r"N[ií]vel\s+M[eé]dio\s+([+-]?\d+(?:[.,]\d+)?)\s*m", re.I)
_RE_CARTA = re.compile(r"Carta\s+([A-Za-z0-9.-]+)", re.I)
_RE_ORGAO = re.compile(r"\s*(.+?)\s+(\d{1,3})\s+Componentes", re.I)


def _dms_para_decimal(graus: str, minutos: str, frac: str | None, hemisferio: str) -> float:
    # Ex.: 05° 46' S -> -5.7667 ; 35° 12'.1 W -> -35.2017
    valor = float(graus) + (float(f"{minutos}.{frac}") if frac else float(minutos)) / 60.0
    if hemisferio.upper() in ("S", "W"):
        valor = -valor
    return round(valor, 4)


def _float_br(texto: str) -> float:
    return round(float(texto.replace(",", ".")), 4)


def extract_header(pdf, port: dict, ano: int, issues: list[str]) -> dict:
    """Extrai o cabeçalho do PDF e mescla com os dados da listagem."""
    texto = ""
    try:
        texto = pdf.pages[0].extract_text() or ""
    except Exception as exc:  # pragma: no cover
        issues.append(f"não foi possível ler o texto do cabeçalho: {exc}")
    plano = re.sub(r"\s+", " ", texto)

    latitude = longitude = None
    m_lat, m_lon = _RE_LAT.search(plano), _RE_LON.search(plano)
    if m_lat:
        latitude = _dms_para_decimal(*m_lat.groups())
    if m_lon:
        longitude = _dms_para_decimal(*m_lon.groups())
    if latitude is None or longitude is None:
        issues.append("coordenadas do PDF não encontradas; usando as da listagem")
        latitude = port.get("latitude")
        longitude = port.get("longitude")
    elif not (-36.0 <= latitude <= 6.0 and -76.0 <= longitude <= -27.0):
        issues.append(f"coordenadas do PDF fora do esperado ({latitude}, {longitude})")

    m_fuso = _RE_FUSO.search(plano)
    fuso = _float_br(m_fuso.group(1)) if m_fuso else None
    if fuso is not None and fuso == int(fuso):
        fuso = float(int(fuso))

    m_nivel = _RE_NIVEL.search(plano)
    nivel_medio = _float_br(m_nivel.group(1)) if m_nivel else None

    m_carta = _RE_CARTA.search(plano)
    carta = m_carta.group(1) if m_carta else None

    orgao = None
    componentes = None
    cauda = plano[m_fuso.end():] if m_fuso else plano
    m_org = _RE_ORGAO.match(cauda)
    if m_org:
        orgao = m_org.group(1).strip(" -")
        componentes = int(m_org.group(2))

    return {
        "slug": port["_slug"],
        "numero": port.get("numero"),
        "nome": port.get("nome"),
        "estado": port.get("estado") or UF_ESTADO.get(port.get("uf") or "", None),
        "uf": port.get("uf") or None,
        "latitude": latitude,
        "longitude": longitude,
        "ano": ano,
        "arquivo": f"portos/{port['_slug']}.json",
        "fuso": fuso,
        "nivel_medio": nivel_medio,
        "carta": carta,
        "orgao": orgao,
        "componentes": componentes,
    }


# --------------------------------------------------------------------------- #
# Leitura dos PDFs - tabela de marés (baseada em caracteres + coordenadas)
# --------------------------------------------------------------------------- #

def _agrupar_linhas(chars: list[dict], tolerancia: float = 1.5) -> list[dict]:
    """Agrupa caracteres em linhas visuais (mesmo 'top' com pequena tolerância)."""
    chars = sorted(chars, key=lambda c: (c["top"], c["x0"]))
    linhas: list[dict] = []
    for c in chars:
        if linhas and abs(c["top"] - linhas[-1]["top"]) <= tolerancia:
            linhas[-1]["chars"].append(c)
            linhas[-1]["top"] = sum(x["top"] for x in linhas[-1]["chars"]) / len(linhas[-1]["chars"])
        else:
            linhas.append({"top": c["top"], "chars": [c]})
    for ln in linhas:
        ln["chars"].sort(key=lambda c: c["x0"])
        ln["text"] = "".join(c["text"] for c in ln["chars"]).replace(" ", "").strip()
    return linhas


def _mes_do_texto(texto: str) -> int | None:
    return _MES_IDX.get(_norm((texto or "").strip(".,:")))


def _identificar_meses(rects: list[dict], words: list[dict]) -> list[int | None]:
    """Descobre o mês de cada coluna (rect).

    O caso normal tem o nome do mês logo acima da coluna. Em alguns PDFs (ex.: 2026 de
    certos portos) a camada de texto dos títulos fica com coordenadas ``top`` fora da
    página, mas preserva o alinhamento horizontal e entre si; por isso há o fallback
    agrupando os nomes de mês por linha (``top``) e casando-os pela posição X.
    """
    candidatos = []
    for w in words:
        mes = _mes_do_texto(w["text"])
        if mes is not None:
            candidatos.append((w, mes, (w["x0"] + w["x1"]) / 2.0))

    meses: list[int | None] = [None] * len(rects)
    usados: set[int] = set()
    for ri, r in enumerate(rects):
        for wi, (w, mes, _) in enumerate(candidatos):
            if wi in usados:
                continue
            if r["x0"] - 2 <= (w["x0"] + w["x1"]) / 2.0 <= r["x1"] + 2 and (
                r["top"] - 10 <= w["top"] <= r["top"] + 30
            ):
                meses[ri] = mes
                usados.add(wi)
                break

    if any(m is None for m in meses):
        # Agrupa os candidatos ainda livres pela linha (top) e escolhe o grupo que
        # cobre o maior número de colunas sem mês.
        grupos: dict[float, dict[int, tuple[float, int, int]]] = {}
        for wi, (w, mes, cx) in enumerate(candidatos):
            if wi in usados:
                continue
            for ri, r in enumerate(rects):
                if meses[ri] is None and r["x0"] - 2 <= cx <= r["x1"] + 2:
                    centro = (r["x0"] + r["x1"]) / 2.0
                    distancia = abs(cx - centro)
                    chave = round(w["top"], 1)
                    atual = grupos.setdefault(chave, {})
                    if ri not in atual or distancia < atual[ri][0]:
                        atual[ri] = (distancia, mes, wi)
                    break
        if grupos:
            melhor = max(grupos.values(), key=lambda por_rect: len(por_rect))
            for ri, (_, mes, wi) in melhor.items():
                meses[ri] = mes
                usados.add(wi)
    return meses


def _parse_page_tables(page) -> list[dict]:
    """Devolve as colunas (mês x subcoluna de dias) encontradas na página."""
    rects = sorted(
        [r for r in page.rects if r["width"] > 80 and r["height"] > 300]
        or [r for r in page.rects if r["height"] > 300],
        key=lambda r: r["x0"],
    )
    if not rects:
        return []
    words = page.extract_words(x_tolerance=2, keep_blank_chars=False)
    meses = _identificar_meses(rects, words)
    cols: list[dict] = []
    for ri, r in enumerate(rects):
        mes = meses[ri]
        mid = (r["x0"] + r["x1"]) / 2.0
        for si, (sx0, sx1) in enumerate(((r["x0"], mid), (mid, r["x1"]))):
            largura = sx1 - sx0
            chars = [
                c for c in page.chars
                if c["text"].strip()
                and sx0 <= (c["x0"] + c["x1"]) / 2.0 < sx1
                and r["top"] + 21 < c["top"] < r["bottom"] - 2
            ]
            dias_c, horas_c, alturas_c = [], [], []
            for c in chars:
                off = (c["x0"] + c["x1"]) / 2.0 - sx0
                if off < 0.33 * largura:
                    dias_c.append(c)
                elif off < 0.62 * largura:
                    horas_c.append(c)
                else:
                    alturas_c.append(c)

            # Alguns PDFs (ex.: 2026 de certos portos) têm a camada de texto dos rótulos de
            # dia/semana fora da página (``top`` gigante), mas com o mesmo alinhamento
            # horizontal e o mesmo espaçamento vertical. Quando a coluna normal ficou sem
            # números de dia, realinha os rótulos "perdidos" pela primeira linha de horários
            # da própria subcoluna.
            if horas_c and not any(_RE_DAY.fullmatch(ln["text"]) for ln in _agrupar_linhas(dias_c)):
                limite_dia = sx0 + 0.33 * largura
                perdidos = [
                    c for c in page.chars
                    if c["text"].strip()
                    and sx0 <= (c["x0"] + c["x1"]) / 2.0 < limite_dia
                    and c["top"] > r["bottom"]
                ]
                if perdidos:
                    top_hora = min(ln["top"] for ln in _agrupar_linhas(horas_c))
                    desloc = min(c["top"] for c in perdidos) - top_hora
                    for c in perdidos:
                        top_real = c["top"] - desloc
                        if r["top"] + 21 < top_real < r["bottom"] - 2:
                            ajustado = dict(c)
                            ajustado["top"] = top_real
                            ajustado["bottom"] = c["bottom"] - desloc
                            dias_c.append(ajustado)
            cols.append({
                "rect": ri,
                "sub": si,
                "mes": mes,
                "linhas_dia": _agrupar_linhas(dias_c),
                "linhas_hora": _agrupar_linhas(horas_c),
                "linhas_altura": _agrupar_linhas(alturas_c),
            })
    return cols


def _extrair_subcoluna(col: dict) -> dict[int, list[dict]]:
    """Interpreta uma subcoluna (metade de um mês) -> {dia: [marés]}."""
    mes = col["mes"]
    if not mes:
        raise ValueError("não foi possível identificar o mês")

    marcas_dia: list[tuple[float, int]] = []
    for ln in col["linhas_dia"]:
        txt = ln["text"]
        if _RE_DAY.fullmatch(txt) and 1 <= int(txt) <= 31:
            marcas_dia.append((ln["top"], int(txt)))
        elif txt and not _RE_WEEKDAY.fullmatch(_norm(txt).upper()):
            raise ValueError(f"texto inesperado na coluna de dias: {txt!r}")
    if not marcas_dia:
        return {}

    horas: list[tuple[float, str]] = []
    for ln in col["linhas_hora"]:
        txt = ln["text"]
        if not _RE_TIME.fullmatch(txt):
            raise ValueError(f"horário inválido: {txt!r}")
        hh, mm = int(txt[:2]), int(txt[2:])
        if hh > 23 or mm > 59:
            raise ValueError(f"horário fora do intervalo: {txt!r}")
        horas.append((ln["top"], f"{hh:02d}:{mm:02d}"))

    alturas: list[tuple[float, float]] = []
    for ln in col["linhas_altura"]:
        txt = ln["text"]
        if not _RE_HEIGHT.fullmatch(txt):
            raise ValueError(f"altura inválida: {txt!r}")
        alturas.append((ln["top"], round(float(txt.replace(",", ".")), 2)))

    if len(horas) != len(alturas):
        raise ValueError(f"{len(horas)} horários para {len(alturas)} alturas")

    marcas_dia.sort(key=lambda x: x[0])
    resultado: dict[int, list[dict]] = {}
    for _, dia in marcas_dia:
        if dia in resultado:
            raise ValueError(f"dia {dia} repetido na mesma coluna")
        resultado[dia] = []

    # Cada maré pertence ao último dia cujo rótulo está na mesma linha (ou
    # ligeiramente acima/abaixo dela). Em alguns PDFs o número do dia fica até
    # ~1,7 pt abaixo do horário da primeira maré do dia; por isso a tolerância.
    TOLERANCIA_DIA = 2.5
    for (top_hora, hora), (top_altura, altura) in zip(horas, alturas):
        if abs(top_hora - top_altura) > 1.0:
            raise ValueError(f"horário {hora} e altura {altura} desalinhados")
        candidatos = [(top_dia, dia) for top_dia, dia in marcas_dia if top_dia <= top_hora + TOLERANCIA_DIA]
        if not candidatos:
            raise ValueError(f"maré {hora} antes do primeiro dia da coluna")
        resultado[candidatos[-1][1]].append({"hora": hora, "altura": altura})
    return resultado


def _dia_valido(dia: dict, ano: int) -> bool:
    m = _RE_DATA.fullmatch(str(dia.get("data", "")))
    if not m:
        return False
    d, mes, a = (int(x) for x in m.groups())
    if a != ano or not (1 <= mes <= 12):
        return False
    if not (1 <= d <= calendar.monthrange(ano, mes)[1]):
        return False
    mares = dia.get("mares")
    if not isinstance(mares, list) or not (1 <= len(mares) <= 12):
        return False
    for mare in mares:
        hora, altura = mare.get("hora"), mare.get("altura")
        if not isinstance(hora, str) or not _RE_HORA.fullmatch(hora):
            return False
        if isinstance(altura, bool) or not isinstance(altura, (int, float)):
            return False
        if not math.isfinite(altura) or not (-5.0 <= float(altura) <= 20.0):
            return False
    return True


def extract_tides(pdf, ano: int) -> tuple[list[dict], list[str]]:
    """Extrai todos os dias/marés do PDF. Devolve (dias_válidos, problemas)."""
    problemas: list[str] = []
    por_mes: dict[int, dict[int, list[dict]]] = {}
    for pi, page in enumerate(pdf.pages):
        colunas = _parse_page_tables(page)
        if not colunas:
            problemas.append(f"página {pi + 1}: tabela de meses não encontrada")
            continue
        for col in colunas:
            mes = col["mes"]
            try:
                dias_col = _extrair_subcoluna(col)
            except Exception as exc:
                problemas.append(f"mês {mes or '?'} (página {pi + 1}): {exc}")
                continue
            if not dias_col:
                continue
            md = por_mes.setdefault(mes, {})
            for dia, mares in dias_col.items():
                if dia in md:
                    problemas.append(f"mês {mes}: dia {dia} duplicado")
                    continue
                md[dia] = mares

    dias: list[dict] = []
    for mes in range(1, 13):
        total_dias = calendar.monthrange(ano, mes)[1]
        md = por_mes.get(mes, {})
        for dia in range(1, total_dias + 1):
            mares = md.get(dia)
            if not mares:
                continue
            mares = sorted(mares, key=lambda m: m["hora"])
            item = {"data": f"{dia:02d}/{mes:02d}/{ano}", "mares": mares}
            if _dia_valido(item, ano):
                dias.append(item)
            else:
                problemas.append(f"dia {item['data']} inválido")
    return dias, problemas


# --------------------------------------------------------------------------- #
# Entrada / saída
# --------------------------------------------------------------------------- #

def _nome_pdf_salvo(port: dict, ano: int) -> str:
    """Mesmo padrão de nome usado por marinha_tabuas_mare.safe_pdf_name."""
    uf = port.get("uf") or "SEM-UF"
    numero = port.get("numero")
    prefixo = f"{numero:02d}" if isinstance(numero, int) else "00"
    nome = f"{prefixo} - {port.get('nome', 'porto')} ({uf}) - {ano}.pdf"
    nome = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", nome)
    nome = re.sub(r"\s+", " ", nome).strip(" .")
    return nome


def _localizar_pdf(pdf_dir: Path, port: dict, ano: int) -> Path | None:
    esperado = pdf_dir / _nome_pdf_salvo(port, ano)
    if esperado.exists():
        return esperado
    numero = port.get("numero")
    if isinstance(numero, int):
        candidatos = sorted(pdf_dir.glob(f"{numero:02d} - *.pdf"))
        if len(candidatos) == 1:
            return candidatos[0]
    return None


def _carregar_portos(pdf_dir: Path, listing_path: Path) -> tuple[list[dict], int | None]:
    if listing_path.exists():
        with listing_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        ano_global = data.get("ano")
        portos: list[dict] = []
        for item in data.get("portos", []):
            if not item.get("uf"):
                # Entrada da Estação Antártica (sem estado/UF): não faz parte do litoral brasileiro.
                continue
            p = dict(item)
            p["_ano"] = p.get("ano") or ano_global
            portos.append(p)
        return portos, ano_global

    # Fallback: deduz tudo a partir dos nomes dos arquivos PDF.
    padrao = re.compile(r"^(\d{1,3})\s*-\s*(.+?)\s*\(([A-Za-z]{2})\)\s*-\s*(\d{4})\.pdf$")
    portos = []
    for arq in sorted(pdf_dir.glob("*.pdf")):
        m = padrao.match(arq.name)
        if not m:
            continue
        numero, nome, uf, ano = m.groups()
        uf = uf.upper()
        portos.append({
            "numero": int(numero),
            "nome": nome.strip(),
            "estado": UF_ESTADO.get(uf),
            "uf": uf,
            "latitude": None,
            "longitude": None,
            "_ano": int(ano),
            "_pdf": arq,
        })
    anos = [p["_ano"] for p in portos]
    return portos, (max(anos) if anos else None)


def _chave_porto(port: dict) -> tuple:
    """Identidade do porto entre anos/diretórios: número ou nome+UF."""
    numero = port.get("numero")
    if isinstance(numero, int):
        return ("numero", numero)
    return ("nome", _norm(port.get("nome") or ""), (port.get("uf") or "").upper())


def _carregar_entradas(
    pdf_dirs: list[Path], ano_atual: int
) -> tuple[dict[tuple, dict], dict[tuple, dict[int, dict]]]:
    """Lê as listagens de várias pastas/anos, mantendo só a janela [ano_atual, ano_atual+1].

    Devolve (canonico, por_ano):
      - canonico[chave]: dados do porto no ano mais recente disponível (para slug/índice);
      - por_ano[chave][ano]: entrada da listagem daquele ano, com a pasta de origem em ``_dir``.
    """
    janela = {ano_atual, ano_atual + 1}
    canonico: dict[tuple, dict] = {}
    por_ano: dict[tuple, dict[int, dict]] = {}

    for pdf_dir in pdf_dirs:
        portos, ano_global = _carregar_portos(pdf_dir, pdf_dir / "portos.json")
        for port in portos:
            ano = port.get("_ano") or ano_global
            if ano is None:
                continue
            ano = int(ano)
            if ano not in janela:
                continue
            entrada = dict(port)
            entrada["_ano"] = ano
            entrada["_dir"] = pdf_dir
            chave = _chave_porto(entrada)
            por_ano.setdefault(chave, {}).setdefault(ano, entrada)
            atual = canonico.get(chave)
            if atual is None or ano > int(atual["_ano"]):
                canonico[chave] = entrada
    return canonico, por_ano


def _chave_data(dia: dict) -> tuple[int, int, int]:
    m = _RE_DATA.fullmatch(str(dia.get("data") or ""))
    if m:
        dd, mm, aaaa = (int(g) for g in m.groups())
        return (aaaa, mm, dd)
    return (9999, 99, 99)


def _escrever_json(caminho: Path, dados) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    texto = json.dumps(dados, ensure_ascii=False, separators=(",", ":"))
    temporario = caminho.with_name(caminho.name + ".tmp")
    temporario.write_text(texto + "\n", encoding="utf-8")
    os.replace(temporario, caminho)


def converter(
    pdf_dirs: Path | str | list[Path | str],
    out_dir: Path,
    min_dias: int = MIN_VALID_DAYS,
    ano_atual: int | None = None,
) -> int:
    """Converte PDFs de uma ou mais pastas, mantendo a janela móvel de 2 anos."""
    if pdfplumber is None:
        print("ERRO: instale as dependências: pip install -r requirements.txt", file=sys.stderr)
        return 1
    if isinstance(pdf_dirs, (str, os.PathLike)):
        pdf_dirs = [pdf_dirs]
    dirs = [Path(d).resolve() for d in pdf_dirs]
    out_dir = Path(out_dir).resolve()
    for d in dirs:
        if not d.is_dir():
            print(f"ERRO: pasta de PDFs não encontrada: {d}", file=sys.stderr)
            return 1
    if ano_atual is None:
        ano_atual = date.today().year
    ano_atual = int(ano_atual)
    janela = {ano_atual, ano_atual + 1}

    canonico, por_ano = _carregar_entradas(dirs, ano_atual)
    if not canonico:
        print(
            f"ERRO: nenhum PDF dos anos {ano_atual} ou {ano_atual + 1} encontrado nas pastas informadas.",
            file=sys.stderr,
        )
        return 1

    portos = sorted(
        canonico.values(), key=lambda p: (p.get("numero") is None, p.get("numero") or 0)
    )
    slugs = build_slugs(portos)
    for p in portos:
        p["_slug"] = slugs[id(p)]
    for chave, entradas_ano in por_ano.items():
        slug = canonico[chave]["_slug"]
        for entrada in entradas_ano.values():
            entrada["_slug"] = slug

    staging = out_dir.parent / (out_dir.name + ".tmp")
    if staging.exists():
        shutil.rmtree(staging)
    (staging / "portos").mkdir(parents=True)

    entradas: list[dict] = []
    anos_indice: set[int] = set()
    falhas: list[str] = []
    total_mares = 0
    total_dias = 0

    try:
        total = len(portos)
        for i, port in enumerate(portos, 1):
            slug = port["_slug"]
            rotulo = f"[{i}/{total}] {slug}"
            chave = _chave_porto(port)
            entradas_ano = por_ano.get(chave, {})
            anos_porto = sorted(ano for ano in entradas_ano if ano in janela)

            dias_por_ano: dict[int, list[dict]] = {}
            cabecalhos: dict[int, dict] = {}
            for ano in anos_porto:
                entrada = entradas_ano[ano]
                pdf_path = entrada.get("_pdf") or _localizar_pdf(entrada["_dir"], entrada, ano)
                if pdf_path is None or not Path(pdf_path).exists():
                    print(f"{rotulo}: PDF de {ano} não encontrado")
                    falhas.append(
                        f"{port.get('numero')} {port.get('nome')}: PDF de {ano} não encontrado"
                    )
                    continue

                problemas: list[str] = []
                dias_ano: list[dict] = []
                try:
                    with pdfplumber.open(str(pdf_path)) as pdf:
                        cabecalho = extract_header(pdf, entrada, ano, problemas)
                        dias_ano, problemas_tides = extract_tides(pdf, ano)
                        problemas.extend(problemas_tides)
                except Exception as exc:
                    falhas.append(
                        f"{port.get('numero')} {port.get('nome')}: erro ao abrir o PDF de {ano} ({exc})"
                    )
                    print(f"{rotulo}: PDF de {ano} IGNORADO (erro ao abrir o PDF: {exc})")
                    continue

                n_dias_ano = len(dias_ano)
                if n_dias_ano < min_dias:
                    print(
                        f"{rotulo}: PDF de {ano} IGNORADO "
                        f"({n_dias_ano} dias válidos; mínimo {min_dias})"
                    )
                    for msg in problemas[:3]:
                        print(f"           - {msg}")
                    falhas.append(
                        f"{port.get('numero')} {port.get('nome')}: apenas {n_dias_ano} dias válidos em {ano}"
                    )
                    continue

                dias_por_ano[ano] = dias_ano
                cabecalhos[ano] = cabecalho

            if not dias_por_ano:
                print(
                    f"{rotulo}: IGNORADO (nenhum ano válido na janela "
                    f"{ano_atual}-{ano_atual + 1})"
                )
                continue

            anos_validos = sorted(dias_por_ano)
            ano_doc = max(anos_validos)
            doc = dict(cabecalhos[ano_doc])
            doc["ano"] = ano_doc
            doc["anos_disponiveis"] = anos_validos

            dias: list[dict] = []
            for ano in anos_validos:
                for dia in dias_por_ano[ano]:
                    m = _RE_DATA.fullmatch(str(dia.get("data") or ""))
                    if m and int(m.group(3)) == ano and ano in janela:
                        dias.append(dia)
            dias.sort(key=_chave_data)
            doc["dias"] = dias

            _escrever_json(staging / "portos" / f"{slug}.json", doc)
            entradas.append({
                "slug": doc["slug"],
                "numero": doc["numero"],
                "nome": doc["nome"],
                "estado": doc["estado"],
                "uf": doc["uf"],
                "latitude": doc["latitude"],
                "longitude": doc["longitude"],
                "ano": doc["ano"],
                "arquivo": doc["arquivo"],
            })
            anos_indice.update(anos_validos)
            n_mares = sum(len(d["mares"]) for d in dias)
            total_mares += n_mares
            total_dias += len(dias)
            anos_txt = ", ".join(str(a) for a in anos_validos)
            extra = f"  ({len(problemas)} aviso(s): {problemas[0]})" if problemas else ""
            print(
                f"{rotulo}: OK  {len(dias)} dias ({anos_txt}), {n_mares} marés{extra}",
                flush=True,
            )

        if not entradas:
            shutil.rmtree(staging, ignore_errors=True)
            print("ERRO: nenhum porto atingiu o mínimo de dias válidos; nada foi gerado.", file=sys.stderr)
            return 1

        entradas.sort(key=lambda e: (e["numero"] is None, e["numero"] or 0))
        indice = {
            "ano": max(anos_indice),
            "anos_disponiveis": sorted(anos_indice),
            "total": len(entradas),
            "portos": entradas,
        }
        _escrever_json(staging / "portos.json", indice)

        if out_dir.exists():
            shutil.rmtree(out_dir)
        os.replace(staging, out_dir)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    print()
    print(
        f"Concluído: {len(entradas)}/{len(portos)} portos convertidos, "
        f"{total_dias} dias e {total_mares} marés (janela {ano_atual}-{ano_atual + 1})."
    )
    print(f"Índice: {out_dir / 'portos.json'}")
    print(f"Portos: {out_dir / 'portos'}")
    if falhas:
        print(f"\n{len(falhas)} falha(s):")
        for msg in falhas:
            print(f"  - {msg}")
        return 1
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _configurar_saida() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="converter_pdfs.py",
        description="Converte os PDFs das Tábuas de Maré (CHM) em JSON leve para o app.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Exemplos:\n"
            "  python scripts/converter_pdfs.py C:\\caminho\\para\\pdfs\n"
            "  python scripts/converter_pdfs.py C:\\...\\dl_2026 C:\\...\\dl_2027 -o dados\n"
            "  python scripts/converter_pdfs.py C:\\...\\dl_2026 C:\\...\\dl_2027 -o dados --ano-atual 2026\n"
        ),
    )
    parser.add_argument(
        "pdf_dirs",
        nargs="+",
        metavar="PDF_DIR",
        help=(
            "pasta(s) com os PDFs baixados (e o portos.json gerado por "
            "marinha_tabuas_mare.py); informe uma pasta por ano para mesclar"
        ),
    )
    parser.add_argument(
        "-o", "--out", default="dados",
        help="pasta de saída (padrão: dados)",
    )
    parser.add_argument(
        "--ano-atual", type=int, default=None,
        help=(
            "ano vigente da janela móvel (padrão: ano corrente do sistema); "
            "são mantidos apenas este ano e o seguinte"
        ),
    )
    parser.add_argument(
        "--min-dias", type=int, default=MIN_VALID_DAYS,
        help=f"mínimo de dias válidos por ano para aproveitar o PDF de um porto (padrão: {MIN_VALID_DAYS})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configurar_saida()
    args = build_parser().parse_args(argv)
    return converter(
        args.pdf_dirs,
        Path(args.out),
        min_dias=args.min_dias,
        ano_atual=args.ano_atual,
    )


if __name__ == "__main__":
    sys.exit(main())
