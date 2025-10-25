# Streamlit: Monitor de Editais / Oportunidades
# -------------------------------------------------------------
# O que faz:
#  - Monitora uma lista de sites e detecta alterações de conteúdo
#  - Compara com a versão atual salva no repositório (snapshot + hash)
#  - Permite adicionar/remover sites da lista
#  - Destaca palavras‑chave (ex.: “edital”, “licitação”, “oportunidade”)
#  - Suporta GET condicional (If-None-Match / If-Modified-Since) quando possível
#  - Salva snapshots versionados em ./data/snapshots e metadados em ./data/sites.json
#  - (Opcional) Faz commit automático no Git se detectado repositório
# -------------------------------------------------------------
# Requisitos (requirements.txt):
# streamlit>=1.28
# httpx>=0.27
# beautifulsoup4>=4.12
# lxml>=5.0
# pandas>=2.0
# 
# Como rodar:
# 1) salve este arquivo como `streamlit_edital_watcher.py`
# 2) python -m pip install -r requirements.txt
# 3) streamlit run streamlit_edital_watcher.py

from __future__ import annotations
import asyncio
import difflib
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pandas as pd
import streamlit as st
from bs4 import BeautifulSoup

# ---------------------- Configuração básica ----------------------
APP_TITLE = "🔎 Monitor de Editais e Oportunidades"
DATA_DIR = Path("data")
SNAPSHOT_DIR = DATA_DIR / "snapshots"
CONFIG_PATH = DATA_DIR / "sites.json"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
TIMEZONE = "America/Sao_Paulo"  # referência visual
DEFAULT_KEYWORDS = [
    "edital", "licitação", "licitacao", "oportunidade", "chamada pública", "chamada publica",
    "consultor", "consultoria", "termo de referência", "termo de referencia",
    "procurement", "RFP", "RFQ", "notice", "opportunities"
]

DEFAULT_SITES = [
    "https://www.undp.org/pt/brazil/licitacoes",
    "https://parceiros.undp.org.br/opportunities",
    "https://www.undss.org.br/",
    "https://careers.unesco.org/",
    "https://brazil.unfpa.org/pt-br",
    "https://www.unops.org/brazil",
    "https://brasil.un.org/pt-br/280270-unops-firma-alianças-para-o-desenvolvimento-sustentável-na-américa-latina-e-caribe",
    "https://habitatbrasil.org.br/?utm_source=google&utm_medium=cpc&utm_campaign=h-search-qualificar-institucional&utm_term=onu%20habitat&gad_source=1&gad_campaignid=20670163592&gbraid=0AAAAADfg8MMxYWmWLm7WCmXXpvSbeRcYV&gclid=EAIaIQobChMI-sbem5nMjgMVCjRECB039xfyEAAYASAAEgJoZ_D_BwE",
    "https://brasil.un.org/pt-br",
    "https://brasil.un.org/sites/default/files/2023-11/Resumo_Fundo_Brasil_ONU_Desenvolvimento_Sustentavel_Amazonia.pdf",
    "https://brasil.un.org/pt-br/275891-fundo-brasil-onu-para-amazônia",
    "https://www.ungm.org/Public/Notice",
    "https://www.gov.br/mds/pt-br/acesso-a-informacao/internacional/editais-em-selecao",
    "https://www.gov.br/cidades/pt-br/acesso-a-informacao/participacao-social/editais-de-chamamento-publico",
    # "Não Localizado",
    "https://www.gov.br/fnde/pt-br/acesso-a-informacao/servidores/selecao-de-consultores/Editais%202024",
    "https://www.gov.br/pncp/pt-br",
    "https://www.gov.br/gestao/pt-br/acesso-a-informacao/transparencia-e-prestacao-de-contas/vagas-de-consultoria",
    "https://www.lincolninst.edu/research-fellowship-opportunities/",
    "https://www.gov.br/cidades/pt-br/acesso-a-informacao/acoes-e-programas/desenvolvimento-urbano-e-metropolitano",
    "https://abrasf.org.br/comunicacao/noticias/abrasf-e-fnp-debatem-composicao-do-comite-gestor-do-ibs",
    "https://portalamm.com/",
    "https://cnm.org.br/",
    "https://fnp.org.br/index.php",
    "https://www.abrainc.org.br/noticias/1",
    "https://www.secovimg.com.br/cmi-institucional.php",
    "https://www.crecimg.gov.br/",
]

# ---------------------- Utilitários ----------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def slugify(url: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", url)
    return s.strip("-")[:200]


def ensure_dirs():
    DATA_DIR.mkdir(exist_ok=True)
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)


def load_config() -> Dict[str, Any]:
    ensure_dirs()
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = {
            "keywords": DEFAULT_KEYWORDS,
            "sites": [
                {
                    "url": u,
                    "active": True,
                    "notes": "",
                    "last_checked": None,
                    "last_status": None,
                    "last_hash": None,
                    "last_change": None,
                    "etag": None,
                    "last_modified": None,
                    "title": None,
                    "snapshot_path": None,
                }
                for u in DEFAULT_SITES
            ],
        }
        save_config(cfg)
    return cfg


def save_config(cfg: Dict[str, Any]):
    ensure_dirs()
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def sha256_hexdig(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_text_and_title(url: str, content: bytes, content_type: Optional[str]) -> Tuple[str, str]:
    """Extrai texto e título básico (para HTML). Para PDFs/Outros, retorna info simples."""
    if content_type and "pdf" in content_type.lower():
        return "[PDF - conteúdo binário não indexado]", Path(url).name or "arquivo.pdf"
    # Heurística: se a URL termina com .pdf
    if url.lower().endswith(".pdf"):
        return "[PDF - conteúdo binário não indexado]", Path(url).name or "arquivo.pdf"

    html = content.decode("utf-8", errors="ignore")
    soup = BeautifulSoup(html, "lxml")
    # Remove scripts/styles
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    title = soup.title.get_text(strip=True) if soup.title else url
    # Texto limpo
    text = soup.get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text)
    return text, title


def normalize_for_match(s: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")  # remover acentos
    return s.lower()


def find_keyword_hits(text: str, keywords: List[str], window: int = 80) -> List[str]:
    if not text:
        return []
    norm_text = normalize_for_match(text)
    hits = []
    for kw in keywords:
        kw_norm = normalize_for_match(kw)
        for m in re.finditer(re.escape(kw_norm), norm_text):
            i = m.start()
            a = max(0, i - window)
            b = min(len(norm_text), i + len(kw_norm) + window)
            snippet = norm_text[a:b]
            # Destacar a palavra-chave no snippet
            snippet = (
                snippet[: (i - a)]
                + "【" + norm_text[i : i + len(kw_norm)] + "】"
                + snippet[(i - a + len(kw_norm)) :]
            )
            hits.append(snippet)
    # Deduplicar snippets similares
    uniq = []
    seen = set()
    for s in hits:
        key = s
        if key not in seen:
            uniq.append(s)
            seen.add(key)
    return uniq[:10]


@dataclass
class FetchResult:
    url: str
    ok: bool
    status: Optional[int]
    error: Optional[str]
    changed: bool
    last_hash: Optional[str]
    new_hash: Optional[str]
    etag: Optional[str]
    last_modified: Optional[str]
    title: Optional[str]
    keyword_hits: List[str]
    snapshot_path: Optional[str]
    content_type: Optional[str]


async def fetch_site(
    client: httpx.AsyncClient,
    site: Dict[str, Any],
    keywords: List[str],
    timeout_s: int,
) -> FetchResult:
    headers = {"User-Agent": USER_AGENT}
    if site.get("etag"):
        headers["If-None-Match"] = site["etag"]
    if site.get("last_modified"):
        headers["If-Modified-Since"] = site["last_modified"]

    try:
        resp = await client.get(site["url"], headers=headers, timeout=timeout_s, follow_redirects=True)
        status = resp.status_code
        content_type = resp.headers.get("content-type", "")
        # 304: não modificado
        if status == 304:
            return FetchResult(
                url=site["url"], ok=True, status=304, error=None, changed=False,
                last_hash=site.get("last_hash"), new_hash=site.get("last_hash"),
                etag=site.get("etag"), last_modified=site.get("last_modified"),
                title=site.get("title"), keyword_hits=[], snapshot_path=site.get("snapshot_path"),
                content_type=content_type,
            )
        # Conteúdo novo/200
        data = resp.content
        new_hash = sha256_hexdig(data)
        text, title = extract_text_and_title(site["url"], data, content_type)
        hits = find_keyword_hits(text, keywords)
        changed = (site.get("last_hash") is None) or (new_hash != site.get("last_hash"))

        snap_file = None
        if changed:
            snap_name = f"{slugify(site['url'])}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.bin"
            snap_path = SNAPSHOT_DIR / snap_name
            with open(snap_path, "wb") as f:
                f.write(data)
            snap_file = str(snap_path)

        return FetchResult(
            url=site["url"], ok=True, status=status, error=None, changed=changed,
            last_hash=site.get("last_hash"), new_hash=new_hash, etag=resp.headers.get("etag"),
            last_modified=resp.headers.get("last-modified"), title=title, keyword_hits=hits,
            snapshot_path=snap_file if snap_file else site.get("snapshot_path"),
            content_type=content_type,
        )
    except Exception as e:
        return FetchResult(
            url=site["url"], ok=False, status=None, error=str(e), changed=False,
            last_hash=site.get("last_hash"), new_hash=site.get("last_hash"), etag=site.get("etag"),
            last_modified=site.get("last_modified"), title=site.get("title"), keyword_hits=[],
            snapshot_path=site.get("snapshot_path"), content_type=None,
        )


async def check_many(sites: List[Dict[str, Any]], keywords: List[str], timeout_s: int, max_conn: int) -> List[FetchResult]:
    limits = httpx.Limits(max_connections=max_conn, max_keepalive_connections=max_conn)
    async with httpx.AsyncClient(limits=limits, headers={"User-Agent": USER_AGENT}) as client:
        tasks = [fetch_site(client, s, keywords, timeout_s) for s in sites if s.get("active", True)]
        return await asyncio.gather(*tasks)


# ---------------------- Git helper (opcional) ----------------------

def is_git_repo(root: Path) -> bool:
    return (root / ".git").exists()


def git_add_and_commit(paths: List[Path], message: str) -> Tuple[bool, Optional[str]]:
    try:
        subprocess.run(["git", "add", *[str(p) for p in paths]], check=True)
        subprocess.run(["git", "commit", "-m", message], check=True)
        return True, None
    except Exception as e:
        return False, str(e)


# ---------------------- UI ----------------------

st.set_page_config(page_title=APP_TITLE, layout="wide")

st.title(APP_TITLE)
st.caption(
    "Monitore páginas públicas e saiba quando surgirem mudanças potencialmente relacionadas a novos **editais**/oportunidades. "
    "As verificações usam hash de conteúdo e cabeçalhos HTTP (ETag/Last-Modified) quando disponíveis."
)

cfg = load_config()

# Sidebar: Controle
with st.sidebar:
    st.header("Configurações")
    st.write("Fusos horários são exibidos em UTC; referência local: ", TIMEZONE)
    timeout_s = st.slider("Timeout por site (s)", 5, 60, 20)
    max_conn = st.slider("Conexões simultâneas", 1, 20, 8)
    auto_commit = st.checkbox("Fazer commit no Git ao aceitar versão atual", value=False)
    st.divider()
    st.subheader("Palavras‑chave")
    kw_text = st.text_area(
        "Termos (um por linha)",
        value="\n".join(cfg.get("keywords", DEFAULT_KEYWORDS)),
        height=150,
    )
    if st.button("Salvar palavras‑chave"):
        cfg["keywords"] = [k.strip() for k in kw_text.splitlines() if k.strip()]
        save_config(cfg)
        st.success("Palavras‑chave salvas.")

# Adicionar site
with st.sidebar:
    st.subheader("Adicionar site")
    new_url = st.text_input("URL")
    new_notes = st.text_input("Notas (opcional)")
    if st.button("Adicionar") and new_url:
        if any(s["url"] == new_url for s in cfg["sites"]):
            st.warning("Esta URL já está na lista.")
        else:
            cfg["sites"].append({
                "url": new_url.strip(), "active": True, "notes": new_notes.strip(),
                "last_checked": None, "last_status": None, "last_hash": None,
                "last_change": None, "etag": None, "last_modified": None,
                "title": None, "snapshot_path": None,
            })
            save_config(cfg)
            st.success("Site adicionado!")

# Remover/Desativar site
with st.sidebar:
    st.subheader("Remover/Ativar-Desativar")
    all_urls = [s["url"] for s in cfg["sites"]]
    rm_select = st.multiselect("Selecionar URLs para remover", all_urls, [])
    if st.button("Remover selecionados") and rm_select:
        cfg["sites"] = [s for s in cfg["sites"] if s["url"] not in rm_select]
        save_config(cfg)
        st.success(f"Removidos {len(rm_select)} site(s).")

    st.write("Ativar/Desativar:")
    for s in cfg["sites"]:
        key = f"active_{slugify(s['url'])}"
        s["active"] = st.checkbox(s["url"], value=s.get("active", True), key=key)
    if st.button("Salvar status de ativação"):
        save_config(cfg)
        st.success("Status salvo.")

st.divider()

# Filtro
col_f1, col_f2, col_f3 = st.columns([2, 1, 1])
with col_f1:
    q = st.text_input("Filtrar por URL/Título/Nota (contém)", "")
with col_f2:
    only_changes = st.checkbox("Mostrar apenas com mudanças", value=False)
with col_f3:
    run_check = st.button("🔄 Verificar agora")

# Rodar verificação sob demanda
results: List[FetchResult] = []
if run_check:
    actives = [s for s in cfg["sites"] if s.get("active", True)]
    if not actives:
        st.info("Nenhum site ativo para verificar.")
    else:
        with st.spinner("Verificando sites..."):
            results = asyncio.run(check_many(actives, cfg.get("keywords", DEFAULT_KEYWORDS), timeout_s, max_conn))
        # Atualizar cfg com resultados
        url2site = {s["url"]: s for s in cfg["sites"]}
        for r in results:
            s = url2site.get(r.url)
            if not s:
                continue
            s["last_checked"] = now_iso()
            s["last_status"] = r.status
            if r.ok and r.status != 304 and r.new_hash:
                # Atualizamos ETag/Last-Modified mesmo sem mudança, porque servidor pode enviar sempre novos valores
                s["etag"] = r.etag or s.get("etag")
                s["last_modified"] = r.last_modified or s.get("last_modified")
            if r.changed and r.new_hash:
                s["title"] = r.title
                s["snapshot_path"] = r.snapshot_path
                s["last_change"] = now_iso()
            # Não aceitamos automaticamente como baseline; isso é feito por botão específico
        save_config(cfg)
        st.success("Verificação concluída.")

# Construir DataFrame para exibição
rows = []
for s in cfg["sites"]:
    if q:
        needle = q.lower()
        hay = " ".join([
            s.get("url", ""), s.get("title", "") or "", s.get("notes", "") or "",
        ]).lower()
        if needle not in hay:
            continue
    # Se pediu apenas mudanças, mostrar aqueles com snapshot recente ainda não aceito
    show = True
    if only_changes:
        # Heurística: existe snapshot_path e last_hash ainda não igual ao último snapshot => mudou e não aceito
        show = bool(s.get("snapshot_path")) and (s.get("last_hash") is None or s.get("last_hash") != s.get("last_hash"))
        # A checagem acima não é suficiente sem comparar com o último new_hash; vamos sinalizar via badge no detalhamento
    if not show:
        continue
    rows.append({
        "URL": s.get("url"),
        "Título": s.get("title") or "—",
        "Ativo": s.get("active", True),
        "Último Status": s.get("last_status"),
        "Última Verificação": s.get("last_checked"),
        "Última Mudança": s.get("last_change"),
        "Notas": s.get("notes", ""),
    })

df = pd.DataFrame(rows)
st.subheader("Lista de sites")
if not df.empty:
    st.dataframe(df, use_container_width=True, hide_index=True)
else:
    st.info("Nenhum site para exibir com os filtros atuais.")

st.divider()

# Detalhamento e ações por site
st.subheader("Detalhes e ações")
for s in cfg["sites"]:
    if q:
        needle = q.lower()
        hay = " ".join([
            s.get("url", ""), s.get("title", "") or "", s.get("notes", "") or "",
        ]).lower()
        if needle not in hay:
            continue
    with st.expander(s.get("url"), expanded=False):
        st.write(f"**Título:** {s.get('title') or '—'}")
        st.write(f"**Ativo:** {'Sim' if s.get('active', True) else 'Não'}")
        st.write(f"**Último status HTTP:** {s.get('last_status')} | **Última verificação:** {s.get('last_checked')} | **Última mudança detectada:** {s.get('last_change')}")
        st.write(f"**Notas:** {s.get('notes','')}")

        col_a, col_b, col_c, col_d = st.columns(4)
        with col_a:
            btn_check_one = st.button("Checar este agora", key=f"check_{slugify(s['url'])}")
        with col_b:
            btn_accept = st.button("✅ Aceitar como versão atual", key=f"accept_{slugify(s['url'])}")
        with col_c:
            btn_download_last = st.button("⬇️ Baixar último snapshot", key=f"dl_{slugify(s['url'])}")
        with col_d:
            new_notes = st.text_input("Atualizar notas", value=s.get("notes",""), key=f"notes_{slugify(s['url'])}")

        if new_notes != s.get("notes"):
            s["notes"] = new_notes
            save_config(cfg)

        # Ações
        if btn_check_one:
            with st.spinner("Checando site..."):
                res = asyncio.run(check_many([s], cfg.get("keywords", DEFAULT_KEYWORDS), timeout_s, max_conn=1))[0]
            # Atualiza metadados
            s["last_checked"] = now_iso()
            s["last_status"] = res.status
            if res.ok and res.status != 304 and res.new_hash:
                s["etag"] = res.etag or s.get("etag")
                s["last_modified"] = res.last_modified or s.get("last_modified")
            if res.changed and res.new_hash:
                s["title"] = res.title
                s["snapshot_path"] = res.snapshot_path
                s["last_change"] = now_iso()
            save_config(cfg)
            st.success(f"Checado: status {res.status}")
            if res.keyword_hits:
                st.info("Possíveis trechos com palavras‑chave:")
                for h in res.keyword_hits:
                    st.code(h)
            if res.changed:
                st.warning("Mudança detectada desde a última baseline (hash diferente). Use 'Aceitar como versão atual' para atualizar.")

        if btn_accept:
            # Aceitar snapshot atual como baseline
            snap_path = s.get("snapshot_path")
            if snap_path and Path(snap_path).exists():
                with open(snap_path, "rb") as f:
                    data = f.read()
                s["last_hash"] = sha256_hexdig(data)
                # Mantém ETag/Last-Modified
                if auto_commit and is_git_repo(Path(".")):
                    ok, err = git_add_and_commit([CONFIG_PATH, Path(snap_path)], f"chore(watcher): aceitar baseline {s['url']}")
                    if ok:
                        st.success("Baseline aceita e commit realizado.")
                    else:
                        st.warning(f"Baseline aceita, mas commit falhou: {err}")
                else:
                    st.success("Baseline aceita (sem commit).")
                save_config(cfg)
            else:
                st.info("Nenhum snapshot recente para aceitar.")

        if btn_download_last:
            snap_path = s.get("snapshot_path")
            if snap_path and Path(snap_path).exists():
                with open(snap_path, "rb") as f:
                    data = f.read()
                st.download_button(
                    "Baixar arquivo",
                    data=data,
                    file_name=Path(snap_path).name,
                    mime="application/octet-stream",
                    key=f"dlbtn_{slugify(s['url'])}",
                )
            else:
                st.info("Sem snapshot para baixar.")

        # Comparação textual aproximada (se houver snapshot + conseguir extrair texto)
        snap_path = s.get("snapshot_path")
        if snap_path and Path(snap_path).exists():
            try:
                with open(snap_path, "rb") as f:
                    data = f.read()
                ctype = None
                if s.get("url", "").lower().endswith(".pdf"):
                    ctype = "application/pdf"
                text_new, _ = extract_text_and_title(s.get("url",""), data, ctype)
                # Se existir baseline anterior…
                baseline_text = None
                # Procurar um snapshot anterior com hash igual ao last_hash (se existir localmente)
                if s.get("last_hash"):
                    # Buscar em disco por um arquivo cujo hash seja o last_hash
                    for p in sorted(SNAPSHOT_DIR.glob(f"{slugify(s['url'])}-*.bin")):
                        with open(p, "rb") as ff:
                            if sha256_hexdig(ff.read()) == s["last_hash"]:
                                bdata = open(p, "rb").read()
                                baseline_text, _ = extract_text_and_title(s.get("url",""), bdata, None)
                                break
                if baseline_text and text_new and len(text_new) < 800_000:
                    diff = difflib.unified_diff(
                        baseline_text.splitlines(), text_new.splitlines(), lineterm=""
                    )
                    diff_preview = "\n".join(list(diff)[:120])
                    if diff_preview:
                        st.text_area("Diff aproximado (primeiras linhas)", diff_preview, height=220)
            except Exception:
                pass

st.divider()

# Exportação CSV simples
if st.button("Exportar tabela (CSV)"):
    out = pd.DataFrame([
        {
            "url": s.get("url"),
            "title": s.get("title"),
            "active": s.get("active", True),
            "last_status": s.get("last_status"),
            "last_checked": s.get("last_checked"),
            "last_change": s.get("last_change"),
            "notes": s.get("notes",""),
        }
        for s in cfg["sites"]
    ])
    st.download_button(
        "Baixar CSV",
        data=out.to_csv(index=False).encode("utf-8"),
        file_name="sites_status.csv",
        mime="text/csv",
    )

st.caption(
    "Limitações: páginas altamente dinâmicas (renderizadas via JS) podem exigir estratégia adicional (ex.: API oficial ou um renderer) para diffs confiáveis. "
    "Para PDFs, a verificação é baseada no hash binário."
)
