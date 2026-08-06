import os
import json
import hashlib
import logging
import requests
import xml.etree.ElementTree as ET
from bs4 import BeautifulSoup
from google import genai
import pywhatkit as kit
import schedule
import time
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse, parse_qs  # Utilizados para tratar e decodificar URLs

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ==========================================
# LOGGING
# ==========================================
logging.basicConfig(
    filename='agente_tjap.log',
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    encoding='utf-8'
)
logger = logging.getLogger(__name__)

# Também exibe logs no console
console_handler = logging.StreamHandler()
console_handler.setLevel(logging.INFO)
logger.addHandler(console_handler)

# ==========================================
# CONFIGURAÇÕES INICIAIS
# ==========================================
CHAVE_API_GEMINI = os.environ.get("GEMINI_API_KEY")
if not CHAVE_API_GEMINI:
    raise ValueError("Defina a variável GEMINI_API_KEY no arquivo .env ou nas variáveis de ambiente do sistema.")

NUMERO_WHATSAPP = os.environ.get("WHATSAPP_NUMBER")
if not NUMERO_WHATSAPP:
    raise ValueError("Defina a variável WHATSAPP_NUMBER no arquivo .env ou nas variáveis de ambiente do sistema.")

# Cada site possui um seletor CSS específico para localizar artigos com precisão.
# O seletor genérico (h1/h2/h3 a) serve como fallback caso o site mude sua estrutura.
SITES_ALVO = [
    {"nome": "Seles Nafes",     "url": "https://selesnafes.com/?s=tjap",               "seletor": "h3.evo-entry-title a, .entry-title a"},
    {"nome": "Diário do Amapá", "url": "https://www.diariodoamapa.com.br/?s=tjap",     "seletor": "div.col-md-7 a, .post-title a"},
    {"nome": "Gazeta do Amapá", "url": "https://agazetadoamapa.com.br/?s=tjap",        "seletor": "h4.entry-title a"},
#    {"nome": "Portal TJAP",     "url": "https://www.tjap.jus.br/portal/noticias.html", "seletor": "a.list-title, .items-row h2 a, .page-header a"},
]

# G1 é acessado via Bing News RSS para evitar links ofuscados do Google News que quebram no WhatsApp.
# O feed é filtrado por site:g1.globo.com para pegar apenas artigos do G1.
G1_RSS_URL = "https://www.bing.com/news/search?q=tjap+site%3ag1.globo.com&format=rss"

# Blog de Rocha publica conteúdo institucional do TJAP (release da Secretaria de Comunicação).
# O feed RSS nativo do WordPress já filtra por palavra-chave, dispensando scraping HTML.
BLOG_ROCHA_RSS_URL = "https://www.blogderocha.com.br/feed/?s=tjap"

# Diário da Gente — portal de notícias local do Amapá.
# Frequência baixa (~1 post/mês sobre TJAP), mas o filtro de 7 dias já descarta publicações antigas.
DIARIO_GENTE_RSS_URL = "https://diariodagente.app/feed/?s=tjap"

# Direito News — portal jurídico nacional que cobre decisões e casos do TJAP.
# Usa Blogger (Atom), cuja estrutura é diferente do RSS WordPress:
# os posts ficam em <entry> com <link rel="alternate"> em vez de <item>/<link>.
# A busca por palavra-chave é feita diretamente na API do Blogger.
DIREITO_NEWS_ATOM_URL = "https://www.direitonews.com.br/feeds/posts/default?q=tjap"

# Ney Pantaleão — migrado de scraping HTML para RSS (mais robusto, sem dependência de seletores CSS).
NEY_PANTALEAO_RSS_URL = "https://neypantaleao.com/feed/?s=tjap"

# Alyne Kaiser — portal local do Amapá, cobre decisões e institucional do TJAP.
ALYNE_KAISER_RSS_URL = "https://alynekaiser.com/feed/?s=tjap"

CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "noticias_enviadas.json")

# Inicializando o cliente oficial do Gemini
cliente_gemini = genai.Client(api_key=CHAVE_API_GEMINI)


# ==========================================
# FUNÇÕES AUXILIARES — CACHE DE DEDUPLICAÇÃO
# ==========================================
def carregar_cache():
    """Carrega o cache de links já enviados (lista de hashes MD5)."""
    try:
        with open(CACHE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []


def salvar_cache(cache):
    """Salva o cache de links já enviados."""
    with open(CACHE_FILE, 'w', encoding='utf-8') as f:
        json.dump(cache, f, ensure_ascii=False, indent=2)


def gerar_hash(url):
    """Gera um hash MD5 a partir da URL para deduplicação."""
    return hashlib.md5(url.encode()).hexdigest()


# ==========================================
# FUNÇÕES DO AGENTE
# ==========================================
def buscar_noticias_rss(nome, rss_url, cache, max_items=10, dias=7):
    """Busca notícias de qualquer feed RSS padrão (WordPress, Atom-like, etc.).

    Parâmetros:
        nome      -- Nome legível da fonte (aparece no relatório).
        rss_url   -- URL do feed RSS.
        cache     -- Lista de hashes já enviados (deduplicação).
        max_items -- Limite de notícias por execução (padrão 10).
        dias      -- Janela de tempo em dias para considerar notícias recentes (padrão 7).
    """
    logger.info(f"Vasculhando: {nome} (via RSS → {rss_url})")
    textos = []
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }

    try:
        resposta = requests.get(rss_url, headers=headers, timeout=15)
        resposta.raise_for_status()

        root = ET.fromstring(resposta.content)
        channel = root.find('channel')
        if channel is None:
            logger.warning(f"RSS de {nome}: tag <channel> não encontrada.")
            return textos

        limite = datetime.now(timezone.utc) - timedelta(days=dias)
        contador = 0

        for item in channel.findall('item'):
            titulo_elem = item.find('title')
            link_elem   = item.find('link')
            pub_date_elem = item.find('pubDate')

            if titulo_elem is None or link_elem is None:
                continue

            # Filtra por data de publicação
            if pub_date_elem is not None and pub_date_elem.text:
                try:
                    data_pub = parsedate_to_datetime(pub_date_elem.text)
                    if data_pub < limite:
                        continue
                except (ValueError, TypeError):
                    pass  # Se não conseguir parsear a data, inclui a notícia

            titulo   = (titulo_elem.text or "").strip()
            link_url = (link_elem.text or "").strip()

            if not titulo or not link_url:
                continue

            url_hash = gerar_hash(link_url)
            if url_hash in cache:
                continue

            textos.append(f"Fonte: {nome}\nTítulo: {titulo}\nLink: {link_url}")
            contador += 1

            if contador >= max_items:
                break

        logger.info(f"{nome} (via RSS): {contador} notícias recentes encontradas.")

    except requests.exceptions.RequestException as e:
        logger.warning(f"Erro ao acessar RSS de {nome}: {e}")
    except ET.ParseError as e:
        logger.warning(f"Erro ao parsear XML do feed RSS de {nome}: {e}")
    except Exception as e:
        logger.error(f"Erro inesperado ao buscar RSS de {nome}: {e}", exc_info=True)

    return textos


def buscar_noticias_atom(nome, atom_url, cache, max_items=10, dias=7):
    """Busca notícias de feeds Atom (ex: Blogger).

    Difere de buscar_noticias_rss porque o Atom usa:
      - <entry> em vez de <item>
      - <link rel='alternate' href='...'> em vez de <link>texto</link>
      - <published> em vez de <pubDate>
    """
    logger.info(f"Vasculhando: {nome} (via Atom → {atom_url})")
    textos = []
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }
    ATOM_NS = 'http://www.w3.org/2005/Atom'

    try:
        resposta = requests.get(atom_url, headers=headers, timeout=15)
        resposta.raise_for_status()

        root = ET.fromstring(resposta.content)
        limite = datetime.now(timezone.utc) - timedelta(days=dias)
        contador = 0

        for entry in root.findall(f'{{{ATOM_NS}}}entry'):
            titulo_elem   = entry.find(f'{{{ATOM_NS}}}title')
            published_elem = entry.find(f'{{{ATOM_NS}}}published')

            # Link é um atributo, não texto: <link rel="alternate" href="..."/>
            link_url = ""
            for link_elem in entry.findall(f'{{{ATOM_NS}}}link'):
                if link_elem.get('rel') == 'alternate':
                    link_url = link_elem.get('href', '')
                    break

            if titulo_elem is None or not link_url:
                continue

            # Filtra por data de publicação (formato ISO 8601: 2026-06-22T12:02:41.121-03:00)
            if published_elem is not None and published_elem.text:
                try:
                    data_pub = datetime.fromisoformat(published_elem.text)
                    if data_pub.tzinfo is None:
                        data_pub = data_pub.replace(tzinfo=timezone.utc)
                    if data_pub < limite:
                        continue
                except (ValueError, TypeError):
                    pass

            titulo = (titulo_elem.text or "").strip()
            if not titulo:
                continue

            url_hash = gerar_hash(link_url)
            if url_hash in cache:
                continue

            textos.append(f"Fonte: {nome}\nTítulo: {titulo}\nLink: {link_url}")
            contador += 1

            if contador >= max_items:
                break

        logger.info(f"{nome} (via Atom): {contador} notícias recentes encontradas.")

    except requests.exceptions.RequestException as e:
        logger.warning(f"Erro ao acessar Atom de {nome}: {e}")
    except ET.ParseError as e:
        logger.warning(f"Erro ao parsear XML do feed Atom de {nome}: {e}")
    except Exception as e:
        logger.error(f"Erro inesperado ao buscar Atom de {nome}: {e}", exc_info=True)

    return textos


def buscar_noticias_g1(cache):
    """Busca notícias do G1 sobre TJAP via Google News RSS (contorna bloqueio JS do G1)."""

    logger.info("Vasculhando: G1 Amapá (via Google News RSS)")
    textos = []
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }

    try:
        resposta = requests.get(G1_RSS_URL, headers=headers, timeout=15)
        resposta.raise_for_status()

        root = ET.fromstring(resposta.content)
        channel = root.find('channel')
        if channel is None:
            logger.warning("RSS do G1: tag <channel> não encontrada.")
            return textos

        # Considera apenas notícias dos últimos 7 dias
        limite = datetime.now(timezone.utc) - timedelta(days=7)

        contador = 0
        for item in channel.findall('item'):
            titulo_elem = item.find('title')
            link_elem = item.find('link')
            pub_date_elem = item.find('pubDate')

            if titulo_elem is None or link_elem is None:
                continue

            # Filtra por data de publicação
            if pub_date_elem is not None and pub_date_elem.text:
                try:
                    data_pub = parsedate_to_datetime(pub_date_elem.text)
                    if data_pub < limite:
                        continue
                except (ValueError, TypeError):
                    pass  # Se não conseguir parsear a data, inclui a notícia

            titulo = titulo_elem.text or ""
            # O Bing às vezes adiciona nomes do site, mas geralmente o link já está limpo
            titulo = titulo.replace(" - G1", "").strip()
            
            # Extrai a URL real decodificada do parâmetro 'url=' do Bing News
            raw_link = link_elem.text or ""
            parsed_url = urlparse(raw_link)
            link_url = parse_qs(parsed_url.query).get('url', [raw_link])[0]

            if not titulo or not link_url:
                continue

            url_hash = gerar_hash(link_url)
            if url_hash in cache:
                continue

            textos.append(f"Fonte: G1 Amapá\nTítulo: {titulo}\nLink: {link_url}")
            contador += 1

            if contador >= 10:
                break

        logger.info(f"G1 (via RSS): {contador} notícias recentes encontradas.")

    except requests.exceptions.RequestException as e:
        logger.warning(f"Erro ao acessar Google News RSS (G1): {e}")
    except ET.ParseError as e:
        logger.warning(f"Erro ao parsear XML do Google News RSS: {e}")
    except Exception as e:
        logger.error(f"Erro inesperado ao buscar G1 via RSS: {e}", exc_info=True)

    return textos

def buscar_noticias():
    """Acessa múltiplos sites de notícias e extrai as manchetes e links do dia."""
    logger.info("Iniciando busca de notícias em múltiplos portais...")
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
    }

    cache = carregar_cache()
    textos_extraidos = []

    for site in SITES_ALVO:
        logger.info(f"Vasculhando: {site['nome']} ({site['url']})")
        try:
            resposta = requests.get(site['url'], headers=headers, timeout=10)
            resposta.raise_for_status()  # Lança exceção se status não for 2xx

            # Usar .content (bytes) permite ao BeautifulSoup detectar o encoding correto
            soup = BeautifulSoup(resposta.content, 'html.parser')

            # Usa seletor CSS específico do site para precisão
            links_encontrados = soup.select(site['seletor'])

            # Fallback: se o seletor específico não retornar nada, tenta genérico
            if not links_encontrados:
                logger.info(f"  Seletor específico vazio para {site['nome']}. Usando fallback genérico (h1/h2/h3/h4).")
                for heading in soup.find_all(['h1', 'h2', 'h3', 'h4']):
                    link = heading.find('a')
                    if not link and heading.parent and heading.parent.name == 'a':
                        link = heading.parent
                    if link:
                        links_encontrados.append(link)

            contador_site = 0
            for link in links_encontrados:
                # Se a tag <a> contém um heading (como no Diário do Amapá), extraímos o texto do heading
                # para evitar puxar o resumo junto com o título
                heading_interno = link.find(['h1', 'h2', 'h3', 'h4', 'h5', 'h6'])
                if heading_interno:
                    titulo = heading_interno.get_text(strip=True)
                else:
                    titulo = link.get_text(strip=True)

                href = link.get('href')

                # Extração opcional de data para Seles Nafes
                data_str = ""
                if site['nome'] == "Seles Nafes":
                    # Procura pelo container pai (geralmente <article>) e busca a classe evo-post-date
                    container = link.find_parent('article') or link.find_parent('div', class_='hentry')
                    if container:
                        date_elem = container.find(class_='evo-post-date')
                        if date_elem:
                            data_str = f" (Data: {date_elem.get_text(strip=True)})"

                if titulo and href:
                    url = urljoin(site['url'], href)
                    url_hash = gerar_hash(url)

                    # Ignora notícias já enviadas anteriormente
                    if url_hash in cache:
                        continue

                    texto_noticia = f"Fonte: {site['nome']}\nTítulo: {titulo}{data_str}\nLink: {url}"
                    textos_extraidos.append(texto_noticia)
                    contador_site += 1

                # Limita a 10 notícias por site para não estourar o limite de tokens da IA
                if contador_site >= 10:
                    break

        except requests.exceptions.HTTPError as e:
            logger.warning(f"Erro HTTP ao acessar {site['nome']}: {e}")
        except requests.exceptions.RequestException as e:
            logger.warning(f"Erro de conexão ao acessar {site['nome']}: {e}")
        except Exception as e:
            logger.error(f"Erro inesperado ao processar {site['nome']}: {e}", exc_info=True)

    # Busca notícias do G1 via Google News RSS
    textos_g1 = buscar_noticias_g1(cache)
    textos_extraidos.extend(textos_g1)

    # Busca notícias do Blog de Rocha via RSS
    textos_blog_rocha = buscar_noticias_rss(
        nome="Blog de Rocha",
        rss_url=BLOG_ROCHA_RSS_URL,
        cache=cache,
    )
    textos_extraidos.extend(textos_blog_rocha)

    # Busca notícias do Diário da Gente via RSS
    textos_diario_gente = buscar_noticias_rss(
        nome="Diário da Gente",
        rss_url=DIARIO_GENTE_RSS_URL,
        cache=cache,
    )
    textos_extraidos.extend(textos_diario_gente)

    # Busca notícias do Direito News via Atom (Blogger)
    textos_direito_news = buscar_noticias_atom(
        nome="Direito News",
        atom_url=DIREITO_NEWS_ATOM_URL,
        cache=cache,
    )
    textos_extraidos.extend(textos_direito_news)

    # Busca notícias do Ney Pantaleão via RSS (migrado do scraping HTML)
    textos_ney = buscar_noticias_rss(
        nome="Ney Pantaleão",
        rss_url=NEY_PANTALEAO_RSS_URL,
        cache=cache,
    )
    textos_extraidos.extend(textos_ney)

    # Busca notícias do Alyne Kaiser via RSS
    textos_alyne = buscar_noticias_rss(
        nome="Alyne Kaiser",
        rss_url=ALYNE_KAISER_RSS_URL,
        cache=cache,
    )
    textos_extraidos.extend(textos_alyne)

    logger.info(f"Total de notícias novas extraídas: {len(textos_extraidos)}")
    return "\n\n".join(textos_extraidos)



def analisar_e_resumir(texto_noticias):
    """Envia as notícias para a IA filtrar o que importa sobre o TJAP."""
    logger.info("Enviando notícias para análise pela IA...")

    prompt = f"""
    Você é um agente de monitoramento de notícias especializado no Tribunal de Justiça do Estado do Amapá (TJAP).

OBJETIVO
Analisar as manchetes e identificar somente notícias realmente relacionadas ao TJAP no dia de Hoje.

Considere como relevantes notícias que envolvam:
- Tribunal de Justiça do Amapá (TJAP)
- Desembargadores
- Juízes
- Magistrados
- Servidores do Judiciário
- Presidência do TJAP
- Corregedoria do TJAP
- Sessões de julgamento
- Concursos, nomeações e posses do TJAP
- Projetos, decisões ou ações institucionais do TJAP
- Eventos oficiais promovidos pelo TJAP

Ignore notícias que apenas mencionem:
- Outros tribunais (STF, STJ, TRT, TRE, TSE, TJSP, TJPA etc.)
- Ministério Público, Defensoria Pública, OAB, Polícia ou outros órgãos, salvo quando o TJAP for um dos protagonistas da notícia.
- Ocorrências policiais, processos ou decisões judiciais sem participação institucional do TJAP.

INSTRUÇÕES

1. Leia todas as manchetes disponíveis.
2. Elimine notícias duplicadas.
3. Considere apenas notícias publicadas recentemente.
4. Caso uma notícia seja relevante, produza um resumo curto e objetivo.

FORMATO DA SAÍDA

Para cada notícia encontrada:

📌 *Título da notícia*

Resumo em até duas linhas explicando o fato principal.

🔗 Link:
https://...

Fonte: Nome do site

------------------------

Caso nenhuma notícia seja encontrada, responda exatamente:

Nenhuma atualização sobre o TJAP hoje.

REGRAS IMPORTANTES

- Não invente informações.
- Não faça suposições.
- Não altere o sentido da notícia.
- Utilize linguagem profissional.
- Mantenha o resumo com no máximo duas linhas.
- Preserve o link original.
- Se houver mais de uma notícia relevante, liste todas em ordem cronológica (mais recente primeiro).

Notícias extraídas:
{texto_noticias}
    """

    try:
        resposta = cliente_gemini.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt
        )
        logger.info("Análise da IA concluída com sucesso.")
        return resposta.text
    except Exception as e:
        logger.error(f"Erro na API do Gemini: {e}")
        return "Erro ao analisar as notícias com IA."


def enviar_relatorio():
    """Executa o fluxo completo e envia a mensagem no WhatsApp."""
    logger.info(f"=== Varredura diária: {datetime.now().strftime('%d/%m/%Y %H:%M')} ===")

    noticias = buscar_noticias()

    if not noticias:
        logger.info("Nenhuma notícia nova extraída dos portais.")
        return

    resumo_ia = analisar_e_resumir(noticias)

    if "Nenhuma atualização sobre o TJAP hoje" in resumo_ia or "Erro ao analisar" in resumo_ia:
        logger.info("Sem novidades do TJAP hoje. Nenhuma mensagem enviada.")
        return

    logger.info("Notícias relevantes encontradas! Preparando envio...")

    agora = datetime.now()
    meses = [
        "janeiro", "fevereiro", "março", "abril", "maio", "junho",
        "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"
    ]
    mes_atual = meses[agora.month - 1]
    dia = agora.strftime('%d')
    ano = agora.year
    horario = agora.strftime('%H:%M')

    # Título e cabeçalho formatados
    cabecalho = f"🖥 - *NISI/TJAP* 🦉\n \n*Macapá-AP, {dia} de {mes_atual} de {ano}  {horario}*"
    mensagem_final = f"{cabecalho}\n\n{resumo_ia}"

    try:
        # sendwhatmsg_instantly evita bugs caso o minuto atual seja 58 ou 59
        kit.sendwhatmsg_instantly(NUMERO_WHATSAPP, mensagem_final, wait_time=20)
        logger.info("Mensagem enviada com sucesso via WhatsApp!")

        # Atualiza o cache com os links enviados para deduplicação futura
        cache = carregar_cache()
        for linha in noticias.split('\n'):
            if linha.startswith('Link: '):
                url = linha.replace('Link: ', '').strip()
                url_hash = gerar_hash(url)
                if url_hash not in cache:
                    cache.append(url_hash)
        # Mantém apenas os últimos 500 registros para não crescer indefinidamente
        cache = cache[-500:]
        salvar_cache(cache)
        logger.info(f"Cache atualizado. Total de registros: {len(cache)}")

    except Exception as e:
        logger.error(f"Erro ao enviar WhatsApp: {e}")


# ==========================================
# TESTE IMEDIATO / AGENDAMENTO
# ==========================================
if __name__ == "__main__":
    logger.info("Agente TJAP iniciado.")
    enviar_relatorio()

    # Caso queira deixar rodando automaticamente todos os dias às 08:00, descomente abaixo:
    # schedule.every().day.at("08:00").do(enviar_relatorio)
    # while True:
    #     schedule.run_pending()
    #     time.sleep(60)
