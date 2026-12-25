#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Converte os PDFs das Tábuas de Maré do CHM/Marinha em JSON leve para o app.

Entrada:
  pasta com os PDFs baixados por ``marinha_tabuas_mare.py`` e o ``portos.json``
  gerado junto (o script também aceita uma pasta só com PDFs, extraindo
  número/nome/UF/ano do nome dos arquivos e as coordenadas do próprio PDF).

Saída (padrão: pasta ``dados``):
  dados/portos.json          índice com os portos convertidos
  dados/portos/<slug>.json   um arquivo por porto (cabeçalho + dias + marés)

Regra de validação: o JSON de um porto só é gerado se a extração produzir pelo
menos ``--min-dias`` (padrão: 300) dias válidos.

Uso:
  python scripts/converter_pdfs.py <pasta_dos_pdfs>
  python scripts/converter_pdfs.py <pasta_dos_pdfs> -o dados
  python scripts/converter_pdfs.py C:\\...\\dl_2027 -o dados --min-dias 300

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
    cols: list[dict] = []
    for ri, r in enumerate(rects):
        mes = None
        for w in words:
            chave = _norm(w["text"].strip(".,:"))
            if (
                chave in _MES_IDX
                and r["x0"] - 2 <= (w["x0"] + w["x1"]) / 2 <= r["x1"] + 2
                and r["top"] - 10 <= w["top"] <= r["top"] + 30
            ):
                mes = _MES_IDX[chave]
                break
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


def _escrever_json(caminho: Path, dados) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    texto = json.dumps(dados, ensure_ascii=False, separators=(",", ":"))
    caminho.write_text(texto + "\n", encoding="utf-8")


def converter(pdf_dir: Path, out_dir: Path, min_dias: int = MIN_VALID_DAYS) -> int:
    if pdfplumber is None:
        print("ERRO: instale as dependências: pip install -r requirements.txt", file=sys.stderr)
        return 1
    pdf_dir = Path(pdf_dir).resolve()
    out_dir = Path(out_dir).resolve()
    if not pdf_dir.is_dir():
        print(f"ERRO: pasta de PDFs não encontrada: {pdf_dir}", file=sys.stderr)
        return 1

    portos, ano_global = _carregar_portos(pdf_dir, pdf_dir / "portos.json")
    if not portos:
        print(f"ERRO: nenhum porto encontrado em {pdf_dir}.", file=sys.stderr)
        return 1
    for p in portos:
        if not p.get("_ano"):
            p["_ano"] = ano_global
    portos = [p for p in portos if p.get("_ano")]
    portos.sort(key=lambda p: (p.get("numero") is None, p.get("numero") or 0))
    slugs = build_slugs(portos)
    for p in portos:
        p["_slug"] = slugs[id(p)]

    staging = out_dir.parent / (out_dir.name + ".tmp")
    if staging.exists():
        shutil.rmtree(staging)
    (staging / "portos").mkdir(parents=True)

    entradas: list[dict] = []
    falhas: list[str] = []
    total_mares = 0
    total_dias = 0

    try:
        total = len(portos)
        for i, port in enumerate(portos, 1):
            ano = int(port["_ano"])
            rotulo = f"[{i}/{total}] {port['_slug']}"
            pdf_path = port.get("_pdf") or _localizar_pdf(pdf_dir, port, ano)
            if pdf_path is None or not Path(pdf_path).exists():
                print(f"{rotulo}: IGNORADO (PDF não encontrado)")
                falhas.append(f"{port.get('numero')} {port.get('nome')}: PDF não encontrado")
                continue

            problemas: list[str] = []
            dias: list[dict] = []
            try:
                with pdfplumber.open(str(pdf_path)) as pdf:
                    cabecalho = extract_header(pdf, port, ano, problemas)
                    dias, problemas_tides = extract_tides(pdf, ano)
                    problemas.extend(problemas_tides)
            except Exception as exc:
                falhas.append(f"{port.get('numero')} {port.get('nome')}: erro ao abrir o PDF ({exc})")
                print(f"{rotulo}: IGNORADO (erro ao abrir o PDF: {exc})")
                continue

            n_dias = len(dias)
            if n_dias < min_dias:
                print(f"{rotulo}: IGNORADO ({n_dias} dias válidos; mínimo {min_dias})")
                for msg in problemas[:3]:
                    print(f"           - {msg}")
                falhas.append(f"{port.get('numero')} {port.get('nome')}: apenas {n_dias} dias válidos")
                continue

            doc = dict(cabecalho)
            doc["dias"] = dias
            _escrever_json(staging / "portos" / f"{port['_slug']}.json", doc)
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
            n_mares = sum(len(d["mares"]) for d in dias)
            total_mares += n_mares
            total_dias += n_dias
            extra = f"  ({len(problemas)} aviso(s): {problemas[0]})" if problemas else ""
            print(f"{rotulo}: OK  {n_dias} dias, {n_mares} marés{extra}", flush=True)

        if not entradas:
            shutil.rmtree(staging, ignore_errors=True)
            print("ERRO: nenhum porto atingiu o mínimo de dias válidos; nada foi gerado.", file=sys.stderr)
            return 1

        entradas.sort(key=lambda e: (e["numero"] is None, e["numero"] or 0))
        anos = [e["ano"] for e in entradas]
        indice = {
            "ano": max(set(anos), key=anos.count),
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
        f"{total_dias} dias e {total_mares} marés."
    )
    print(f"Índice: {out_dir / 'portos.json'}")
    print(f"Portos: {out_dir / 'portos'}")
    if falhas:
        print(f"\n{len(falhas)} porto(s) não gerado(s):")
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
            "  python scripts/converter_pdfs.py C:\\caminho\\para\\pdfs -o dados\n"
        ),
    )
    parser.add_argument(
        "pdf_dir",
        help="pasta com os PDFs baixados (e o portos.json gerado por marinha_tabuas_mare.py)",
    )
    parser.add_argument(
        "-o", "--out", default="dados",
        help="pasta de saída (padrão: dados)",
    )
    parser.add_argument(
        "--min-dias", type=int, default=MIN_VALID_DAYS,
        help=f"mínimo de dias válidos para gerar o JSON de um porto (padrão: {MIN_VALID_DAYS})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configurar_saida()
    args = build_parser().parse_args(argv)
    return converter(Path(args.pdf_dir), Path(args.out), min_dias=args.min_dias)


if __name__ == "__main__":
    sys.exit(main())
