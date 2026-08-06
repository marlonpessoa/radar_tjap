"""
Consulta assistida de processos no PJe/TJAP por CPF.

Como funciona:
1. Na primeira execução, uma janela do Chromium abre e você faz login
   manualmente no PJe (usuário e senha). A sessão fica salva na pasta de
   perfil (ver PROFILE_DIR abaixo), então nas próximas execuções você já
   abre logado.
2. O script preenche automaticamente o campo de CPF na tela de consulta
   e clica em "Pesquisar" (o reCAPTCHA fica desativado para usuários
   autenticados nesse fluxo).
3. Espera a tabela de resultados carregar via AJAX, extrai os dados e
   salva em JSON (e imprime um resumo no terminal).

Instalação (uma vez só):
    pip install playwright --break-system-packages
    playwright install chromium

Uso:
    python consulta_pje_tjap.py 12345678900
    python consulta_pje_tjap.py 12345678900 --out resultado.json
"""

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

CONSULTA_URL = "https://pje.tjap.jus.br/1g/Processo/ConsultaProcesso/listView.seam"

# IMPORTANTE: o perfil do Chromium precisa ficar em disco local, NUNCA em
# pasta sincronizada (Google Drive, OneDrive, Dropbox etc.). Sincronizadores
# interceptam as escritas de arquivo e travam o lock que o Chromium cria ao
# iniciar, causando TimeoutError em launch_persistent_context.
#
# Por padrão usamos uma pasta fixa em disco local do usuário. Pode-se
# sobrescrever com a variável de ambiente PJE_PROFILE_DIR se quiser.
PROFILE_DIR = Path(
    os.environ.get("PJE_PROFILE_DIR")
    or (Path(tempfile.gettempdir()) / "pje_tjap_profile")
)

# Colunas na mesma ordem em que aparecem na tabela de resultados do PJe
COLUNAS = [
    "processo",
    "caracteristicas",
    "orgao_julgador",
    "autuado_em",
    "classe_judicial",
    "polo_ativo",
    "polo_passivo",
    "no_atual",
    "ultima_movimentacao",
]


def formatar_cpf(cpf: str) -> str:
    """Recebe só dígitos e devolve no formato 000.000.000-00 exigido pela máscara do campo."""
    digitos = re.sub(r"\D", "", cpf)
    if len(digitos) != 11:
        raise ValueError(f"CPF deve ter 11 dígitos, recebido: {cpf!r}")
    return f"{digitos[0:3]}.{digitos[3:6]}.{digitos[6:9]}-{digitos[9:11]}"


def consultar(cpf: str, out_path: Path) -> None:
    cpf_formatado = formatar_cpf(cpf)
    PROFILE_DIR.mkdir(exist_ok=True)

    with sync_playwright() as p:
        # Perfil persistente: cookies/sessão de login ficam salvos aqui
        # entre execuções, assim como um navegador comum.
        context = p.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            headless=False,
            args=["--start-maximized"],
            no_viewport=True,
        )
        page = context.pages[0] if context.pages else context.new_page()

        print(f"Abrindo consulta de processos no PJe/TJAP...")
        page.goto(CONSULTA_URL, wait_until="domcontentloaded")

        # Se a sessão expirou ou é o primeiro uso, o PJe deve redirecionar
        # para a tela de login. Detectamos isso pela ausência do campo de CPF.
        campo_cpf_selector = "input#fPP\\:dpDec\\:documentoParte"
        try:
            page.wait_for_selector(campo_cpf_selector, timeout=5000)
        except PlaywrightTimeoutError:
            print(
                "\nParece que você não está logado (ou a sessão expirou).\n"
                "Faça login manualmente na janela do navegador.\n"
                "Depois de logado, volte aqui e pressione ENTER."
            )
            input(">> Pressione ENTER após concluir o login... ")
            page.goto(CONSULTA_URL, wait_until="domcontentloaded")
            page.wait_for_selector(campo_cpf_selector, timeout=15000)

        # Garante que o radio "CPF" está selecionado (não CNPJ)
        radio_cpf = page.locator("input#cpf")
        if radio_cpf.count() > 0 and not radio_cpf.is_checked():
            radio_cpf.check()

        # Preenche o campo de CPF
        campo_cpf = page.locator(campo_cpf_selector)
        campo_cpf.click()
        campo_cpf.fill("")
        campo_cpf.type(cpf_formatado, delay=30)

        print(f"\nCPF preenchido: {cpf_formatado}\nClicando em 'Pesquisar'...")

        tbody_selector = "table#fPP\\:processosTable tbody#fPP\\:processosTable\\:tb"
        botao_pesquisar = page.locator("input#fPP\\:searchProcessos")
        botao_pesquisar.click()

        # A pesquisa é um submit AJAX parcial (RichFaces/A4J), não um reload
        # de página. Esperamos a rede acalmar e damos uma folga extra para
        # o DOM da tabela terminar de ser substituído.
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except PlaywrightTimeoutError:
            pass
        page.wait_for_timeout(1000)

        # Espera ativamente até que a tabela tenha linhas OU até estourar o timeout
        try:
            page.wait_for_selector(f"{tbody_selector} tr", timeout=10000)
        except PlaywrightTimeoutError:
            # Pode ser "nenhum resultado encontrado" em vez de erro real.
            mensagem = page.locator("dl#fPP\\:j_id479")
            texto_msg = mensagem.inner_text().strip() if mensagem.count() > 0 else ""
            print(
                "Nenhum resultado encontrado para esse CPF."
                + (f" Mensagem do sistema: {texto_msg}" if texto_msg else "")
            )
            context.close()
            return

        linhas = page.locator(f"{tbody_selector} tr")
        total = linhas.count()

        if total == 0:
            print("Nenhum resultado encontrado na tabela (ou o layout mudou).")
            context.close()
            return

        resultados = []
        for i in range(total):
            celulas = linhas.nth(i).locator("td")
            n_celulas = celulas.count()
            registro = {}
            for idx, nome_coluna in enumerate(COLUNAS):
                if idx < n_celulas:
                    texto = celulas.nth(idx).inner_text().strip()
                else:
                    texto = ""
                registro[nome_coluna] = texto
            resultados.append(registro)

        out_path.write_text(
            json.dumps(resultados, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        print(f"\n{len(resultados)} processo(s) encontrado(s). Salvo em: {out_path}\n")
        for r in resultados:
            print(f"- {r['processo']} | {r['classe_judicial']} | {r['ultima_movimentacao']}")

        context.close()


def main():
    parser = argparse.ArgumentParser(description="Consulta assistida de processos por CPF no PJe/TJAP.")
    parser.add_argument("cpf", help="CPF a consultar (com ou sem pontuação)")
    parser.add_argument(
        "--out", default="resultado_pje.json", help="Arquivo de saída JSON (padrão: resultado_pje.json)"
    )
    args = parser.parse_args()

    try:
        consultar(args.cpf, Path(args.out))
    except ValueError as e:
        print(f"Erro: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()