#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Atualiza os dados das Tábuas de Maré mantendo uma janela móvel de 2 anos.

Fluxo (pensado para ser chamado pelo ATUALIZAR_TABUAS.bat e pelo GitHub Actions):

  1. Calcula a janela [ano_atual, ano_atual + 1] (ano_atual = ano corrente).
  2. Baixa os PDFs de cada ano da janela que ainda não estejam completos no
     diretório de trabalho (cache fora do repositório). Em dezembro, o ano
     seguinte normalmente acabou de ser publicado e o ano vigente já está no
     cache da execução anterior.
  3. Converte/mescla os PDFs em ``dados/`` com ``converter_pdfs.py``: o ano
     retrasado sai da janela e deixa de existir nos JSONs; os dois anos da
     janela ficam no mesmo arquivo por porto, ordenados por data.
  4. Faz ``git add dados``, ``git commit`` e ``git push`` (pode ser pulado com
     ``--sem-publicar`` para testes).

Se as tábuas do ano seguinte ainda não tiverem sido publicadas no site da
Marinha, nada é alterado em ``dados/`` e o script termina sem erro.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import converter_pdfs  # noqa: E402
import marinha_tabuas_mare  # noqa: E402


def _configurar_saida() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _git(repo: Path, *args: str, capturar: bool = False) -> subprocess.CompletedProcess:
    cmd = ["git", "-C", str(repo), *args]
    if capturar:
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    return subprocess.run(cmd, check=False)


def _git_saida(repo: Path, *args: str) -> str:
    r = _git(repo, *args, capturar=True)
    return (r.stdout or "").strip() if r.returncode == 0 else ""


def _pasta_completa(pasta: Path, ano: int) -> bool:
    """True quando ``pasta`` tem o portos.json daquele ano e todos os PDFs válidos."""
    listagem = pasta / "portos.json"
    if not listagem.is_file():
        return False
    try:
        dados = json.loads(listagem.read_text(encoding="utf-8"))
    except Exception:
        return False
    if dados.get("ano") != ano:
        return False
    portos = [p for p in (dados.get("portos") or []) if p.get("uf")]
    if not portos:
        return False
    for port in portos:
        arq = pasta / marinha_tabuas_mare.safe_pdf_name(port, ano)
        if not arq.is_file() or arq.stat().st_size <= 1000:
            return False
    return True


def _baixar_ano(
    ano: int, pasta: Path, workers: int, perfil: str | None
) -> str:
    """Baixa os PDFs de ``ano``. Devolve 'ok' ou 'indisponivel' (ano não publicado)."""
    try:
        payload = marinha_tabuas_mare.fetch_ports(
            year=ano, include_antarctica=False, profile_dir=perfil, verbose=True
        )
    except RuntimeError as exc:
        texto = str(exc).lower()
        if "não encontrado" in texto or "nao encontrado" in texto:
            return "indisponivel"
        raise

    pasta.mkdir(parents=True, exist_ok=True)
    temporario = pasta / "portos.json.tmp"
    temporario.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(temporario, pasta / "portos.json")

    portos = payload.get("portos") or []
    print(f"Baixando {len(portos)} PDFs de {ano} para {pasta} ...", flush=True)
    done, failed = marinha_tabuas_mare.download_ports(
        portos, ano, pasta, workers=workers
    )
    print(f"Ano {ano}: {done} OK, {failed} falha(s).", flush=True)
    if failed or not _pasta_completa(pasta, ano):
        raise RuntimeError(f"download incompleto dos PDFs de {ano}")
    return "ok"


def _restaurar_dados(repo: Path) -> None:
    print("Restaurando dados/ a partir do último commit...", file=sys.stderr)
    _git(repo, "checkout", "--", "dados")


def _publicar(repo: Path, ano_atual: int) -> int:
    status = _git(repo, "status", "--porcelain", "--", "dados", capturar=True)
    if status.returncode != 0:
        print("ERRO: não foi possível consultar o git.", file=sys.stderr)
        print(status.stdout, file=sys.stderr)
        return 1

    if not status.stdout.strip():
        # Pode haver commit de uma execução anterior cujo push falhou.
        pendentes = _git_saida(repo, "rev-list", "--count", "@{u}..HEAD")
        try:
            pendentes_n = int(pendentes) if pendentes else 0
        except ValueError:
            pendentes_n = 0
        if pendentes_n > 0:
            print(f"Há {pendentes_n} commit(s) local(is) ainda não enviado(s); fazendo push...")
            push = _git(repo, "push")
            if push.returncode != 0:
                print("ERRO: git push falhou.", file=sys.stderr)
                return 1
            print("Push concluído.")
        else:
            print("Nenhuma mudança em dados/; nada para publicar.")
        return 0

    if _git(repo, "add", "dados").returncode != 0:
        print("ERRO: git add dados falhou.", file=sys.stderr)
        return 1
    mensagem = f"Mantem janela de 2 anos ({ano_atual}-{ano_atual + 1})"
    if _git(repo, "commit", "-m", mensagem).returncode != 0:
        print("ERRO: git commit falhou.", file=sys.stderr)
        return 1
    if _git(repo, "push").returncode != 0:
        print(
            "ERRO: git push falhou (o commit foi criado localmente; "
            "rode o .bat novamente ou 'git push' para enviar).",
            file=sys.stderr,
        )
        return 1
    print(f"Publicado no GitHub: {mensagem}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="atualizar_tabuas.py",
        description=(
            "Baixa as tábuas do ano atual e do próximo, mescla em dados/ "
            "(janela móvel de 2 anos) e publica no GitHub."
        ),
    )
    parser.add_argument(
        "--ano-atual", type=int, default=None,
        help="ano vigente da janela (padrão: ano corrente do sistema)",
    )
    parser.add_argument(
        "--work-dir", default=None,
        help=(
            "pasta de cache dos PDFs (padrão: <temp>/atualizar_tabuas_mares); "
            "os downloads ficam em <work-dir>/dl_<ano>"
        ),
    )
    parser.add_argument(
        "--repo", default=str(REPO_DIR),
        help="pasta do repositório (padrão: pasta acima de scripts/)",
    )
    parser.add_argument(
        "--profile", default=None,
        help="pasta do perfil do Chrome usado para acessar o site da Marinha",
    )
    parser.add_argument(
        "--workers", type=int, default=6,
        help="downloads de PDF em paralelo (padrão: 6)",
    )
    parser.add_argument(
        "--min-dias", type=int, default=converter_pdfs.MIN_VALID_DAYS,
        help=(
            "mínimo de dias válidos por ano/porto para aproveitar o PDF "
            f"(padrão: {converter_pdfs.MIN_VALID_DAYS})"
        ),
    )
    parser.add_argument(
        "--sem-publicar", action="store_true",
        help="não faz commit/push; apenas baixa e atualiza dados/",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configurar_saida()
    args = build_parser().parse_args(argv)

    ano_atual = args.ano_atual if args.ano_atual is not None else date.today().year
    anos = (ano_atual, ano_atual + 1)
    repo = Path(args.repo).expanduser().resolve()
    work_dir = (
        Path(os.path.expandvars(os.path.expanduser(args.work_dir))).resolve()
        if args.work_dir
        else Path(tempfile.gettempdir()) / "atualizar_tabuas_mares"
    )

    if not (repo / ".git").exists():
        print(f"ERRO: repositório git não encontrado em {repo}", file=sys.stderr)
        return 1
    if not (repo / "scripts" / "converter_pdfs.py").is_file():
        print(f"ERRO: scripts/converter_pdfs.py não encontrado em {repo}", file=sys.stderr)
        return 1

    status = _git(repo, "status", "--porcelain", "--", "dados", capturar=True)
    if status.returncode != 0:
        print("ERRO: não foi possível consultar o git.", file=sys.stderr)
        print(status.stdout, file=sys.stderr)
        return 1
    if status.stdout.strip():
        print(
            "ERRO: existem alterações não commitadas em dados/. "
            "Resolva-as antes de atualizar (ex.: git status / git checkout -- dados).",
            file=sys.stderr,
        )
        print(status.stdout, file=sys.stderr)
        return 1

    print(f"Janela móvel de 2 anos: {anos[0]} e {anos[1]}")
    print(f"PDFs (cache): {work_dir}")

    for ano in anos:
        pasta = work_dir / f"dl_{ano}"
        if _pasta_completa(pasta, ano):
            print(f"[ok] PDFs de {ano} já estão completos em {pasta}.")
            continue
        try:
            situacao = _baixar_ano(ano, pasta, args.workers, args.profile)
        except Exception as exc:
            print(f"ERRO ao baixar as tábuas de {ano}: {exc}", file=sys.stderr)
            return 1
        if situacao == "indisponivel":
            if ano == anos[1]:
                print(
                    f"[aviso] As tábuas de {ano} ainda não foram publicadas no site da Marinha."
                )
                print("Nenhuma alteração foi feita em dados/. "
                      "Tente novamente quando forem publicadas.")
                return 0
            print(f"ERRO: as tábuas de {ano} não estão disponíveis no site da Marinha.", file=sys.stderr)
            return 1

    pastas = [work_dir / f"dl_{ano}" for ano in anos]
    print()
    try:
        rc = converter_pdfs.converter(
            pastas,
            repo / "dados",
            min_dias=args.min_dias,
            ano_atual=ano_atual,
        )
    except Exception as exc:
        print(f"ERRO durante a conversão: {exc}", file=sys.stderr)
        _restaurar_dados(repo)
        return 1
    if rc != 0:
        print(
            "ERRO: a conversão não completou todos os portos; dados/ foi restaurado.",
            file=sys.stderr,
        )
        _restaurar_dados(repo)
        return 1

    if args.sem_publicar:
        print("Modo --sem-publicar: dados/ atualizado, sem commit/push.")
        return 0

    print()
    return _publicar(repo, ano_atual)


if __name__ == "__main__":
    sys.exit(main())
