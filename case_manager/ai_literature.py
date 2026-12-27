"""Published literature for the AI workspace: PubMed searches, and the PDFs of open-access articles from NCBI's PMC
dataset (which is there for programs to read). Only these two hosts are ever asked, with a search phrase or a PubMed
number: what Claude gives can't choose the address. Nothing identifying the user or the site is sent."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
PMC_DATA = "https://pmc-oa-opendata.s3.amazonaws.com/"
TOOL = "case-literature"
MAX_PDF_BYTES = 20 * 1024 * 1024
TIMEOUT = 30

_turn = threading.Lock()


class Unavailable(Exception):
    """Why something couldn't be fetched, in words for Claude."""


def _get(url: str, limit: int = 4 * 1024 * 1024) -> bytes:
    if url.startswith(EUTILS):
        with _turn:  # NCBI allows three requests a second
            time.sleep(0.4)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": TOOL}), timeout=TIMEOUT) as r:
            data = r.read(limit + 1)
    except OSError as exc:
        raise Unavailable(f"The literature service did not answer ({type(exc).__name__}).") from exc
    if len(data) > limit:
        raise Unavailable("That file is too large.")
    return data


def _eutils(name: str, **params) -> bytes:
    return _get(EUTILS + name + ".fcgi?" + urllib.parse.urlencode({**params, "db": "pubmed", "tool": TOOL}))


def _text(node) -> str:
    return " ".join("".join(node.itertext()).split()) if node is not None else ""


def articles(pmids: list[str]) -> list[dict]:
    if not pmids:
        return []
    root = ET.fromstring(_eutils("efetch", id=",".join(pmids), retmode="xml"))
    found = []
    for entry in root.findall("PubmedArticle"):
        article = entry.find("MedlineCitation/Article")
        pmid = _text(entry.find("MedlineCitation/PMID"))
        ids = {i.get("IdType"): _text(i) for i in entry.findall("PubmedData/ArticleIdList/ArticleId")}
        authors = [_text(a.find("LastName")) + " " + _text(a.find("Initials")) for a in article.findall("AuthorList/Author")
                   if a.find("LastName") is not None]
        date = article.find("Journal/JournalIssue/PubDate")
        year = _text(date.find("Year")) or _text(date.find("MedlineDate"))[:4] if date is not None else ""
        found.append({
            "pmid": pmid, "title": _text(article.find("ArticleTitle")), "journal": _text(article.find("Journal/Title")),
            "year": year, "authors": ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else ""),
            "types": [_text(t) for t in article.findall("PublicationTypeList/PublicationType")],
            "abstract": " ".join(_text(t) for t in article.findall("Abstract/AbstractText"))[:1800],
            "pmcid": ids.get("pmc"), "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"})
    return found


def search(query: str, count: int = 8) -> list[dict]:
    reply = json.loads(_eutils("esearch", term=query[:300], retmax=count, retmode="json", sort="relevance"))
    return articles([p for p in reply.get("esearchresult", {}).get("idlist", []) if p.isdigit()])


def open_pdf(pmcid: str) -> tuple[bytes, str]:
    """(the PDF, its licence) of an article in PMC's open-access set."""
    if not re.fullmatch(r"PMC\d{1,10}", pmcid or ""):
        raise Unavailable("This article isn't in PubMed Central, so there is no PDF to save. Give its link instead.")
    listing = _get(PMC_DATA + "?" + urllib.parse.urlencode({"list-type": 2, "prefix": pmcid + "."})).decode("utf-8")
    versions = [int(v) for v in re.findall(rf"<Key>{pmcid}\.(\d+)/{pmcid}\.\d+\.pdf</Key>", listing)]
    if not versions:
        raise Unavailable("There is no open-access PDF of this article. Give its link instead.")
    name = f"{pmcid}.{max(versions)}"
    about = json.loads(_get(f"{PMC_DATA}{name}/{name}.json"))
    if about.get("is_retracted"):
        raise Unavailable("This article has been retracted. Do not rely on it.")
    if not about.get("is_pmc_openaccess"):
        raise Unavailable("This article isn't open access, so it may not be saved. Give its link instead.")
    return _get(f"{PMC_DATA}{name}/{name}.pdf", MAX_PDF_BYTES), str(about.get("license_code") or "not stated")
