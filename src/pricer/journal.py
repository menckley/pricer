"""Journal des pricings sur GitHub, dans un dépôt privé dédié (PRICER_JOURNAL_REPO) : un commit par pricing.

    pricings/journal.csv                     une ligne par pricing (append-only)
    pricings/AAAA/MM/<horodatage>_<libellé>.json   l'essentiel : définition compacte du produit (pas la série
                                             horaire), construction du prix, couverture, stratégies, risque,
                                             marge, avertissements, paramètres

Le détail complet (position heure par heure, échantillons de risque…) reste téléchargeable dans l'application.
Écriture par l'API Git Data de GitHub (blobs → arbre → commit → mise à jour de la branche). Si un autre
pricing a été archivé entre-temps, la mise à jour est refaite (5 tentatives, attente
exponentielle) ; rien n'est jamais écrasé ni supprimé.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import math
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime

import requests

from pricer import __version__
from pricer.archive import _clean, slug
from pricer.market import Market, environment_info
from pricer.quote import Quote

API = "https://api.github.com"
JOURNAL = "pricings/journal.csv"
REPO_ENV = "PRICER_JOURNAL_REPO"        # dépôt PRIVÉ « propriétaire/nom » du journal (jamais le dépôt de code)
CODE_REPO = "menckley/pricer"           # dépôt de code, public : refusé comme cible du journal
ATTEMPTS = 5                            # tentatives de mise à jour de la branche (conflit = 422)
BACKOFF_S = 0.5                         # attente avant la 2e tentative, doublée à chaque fois
COLUMNS = ["id", "priced_at_utc", "label", "product", "side", "settlement", "delivery_start", "delivery_end",
           "volume_mwh", "fair_price", "offer_price", "margin_eur", "margin_rule", "risk_cost_eur", "hedging",
           "pricing_date", "pricer_version", "folder"]          # « folder » : chemin du fichier JSON du pricing
# Schéma v2 (optionnel) : client, drapeau d'essai, statut commercial initial ; le statut ultérieur est dans STATUTS.
COLUMNS_V2 = [*COLUMNS, "client", "is_test", "status", "won_price"]
STATUTS = "pricings/statuts.csv"        # événements de statut, append-only : le dernier événement d'un id fait foi
STATUS_COLUMNS = ["event_at_utc", "id", "status", "won_price", "note"]
STATUS_VALUES = ("envoyé", "gagné", "perdu", "expiré")


@dataclass(frozen=True)
class Archived:
    id: str
    folder: str
    commit: str
    url: str


def _records(df) -> list:
    return [] if df is None or df.empty else json.loads(df.reset_index().to_json(orient="records", date_format="iso"))


def pricing_files(mkt: Market, q: Quote, label: str, now: datetime | None = None, *, client: str | None = None,
                  is_test: bool | None = None) -> tuple[dict[str, bytes], dict]:
    """Fichier léger du pricing (chemin dans le dépôt → contenu) et ligne du journal.

    Sans `client` ni `is_test`, la ligne reste au schéma v1 (COLUMNS) ; sinon schéma v2 avec statut « envoyé »."""
    now = now or datetime.now(UTC)
    pid = f"{now:%Y%m%dT%H%M%SZ}_{slug(label)[:60]}"
    path = f"pricings/{now:%Y/%m}/{pid}.json"
    days = mkt.day[q.product.mw.index]
    record = {
        "id": pid, "priced_at_utc": now.isoformat(timespec="seconds"), "label": label,
        "product": {"name": q.product.name, "spec": q.product.spec, "physical": q.product.physical,
                    "side": q.side, "delivery_start": str(days.min()), "delivery_end": str(days.max()),
                    "hours": int(len(q.product.mw)), "volume_mwh": q.volume},
        "fair_price": q.fair_price, "offer_price": q.price,
        "price_build_up": _records(q.lines),
        "hedging": q.context["strategy selected"], "hedge": _records(q.hedge.table),
        "strategies": _records(q.strategies),
        "risk": {"cost_eur": q.risk.cost, "sigma_eur": q.risk.sigma, "confidence": q.risk.confidence,
                 "by_month": _records(q.risk.by_month)},
        "deviation": None if q.deviation is None else {
            "cost_eur": q.deviation.cost, "sigma_eur": q.deviation.sigma, "method": q.deviation.method,
            "by_month": _records(q.deviation.by_month)},
        "indexation": None if q.indexation is None else {
            **{k: v for k, v in q.indexation.items() if k != "by_month"},
            "by_month": _records(q.indexation["by_month"])},
        "option": None if q.option is None else {
            **{k: v for k, v in q.option.items() if k not in ("legs", "smile")},
            "legs": _records(q.option["legs"]), "smile": _records(q.option["smile"])},
        "margin": {"eur": q.margin.eur, "rule": q.margin.rule, **q.margin.detail},
        "warnings": q.warnings, "context": q.context,
        "curve": {"pricing_date": str(mkt.pricing_date), "method": mkt.meta.get("method"),
                  "code_version": mkt.meta.get("code_version")},
        "pricer_version": __version__, "environment": environment_info(),
    }
    data = json.dumps(_clean(record), indent=1, ensure_ascii=False, default=str).encode("utf-8")
    row = {"id": pid, "priced_at_utc": now.isoformat(timespec="seconds"), "label": label,
           "product": q.product.name, "side": q.side,
           "settlement": "physical" if q.product.physical else "financial swap",
           "delivery_start": str(days.min()), "delivery_end": str(days.max()),
           "volume_mwh": round(q.volume, 3), "fair_price": round(q.fair_price, 4), "offer_price": round(q.price, 4),
           "margin_eur": round(q.margin.eur, 2), "margin_rule": q.margin.rule, "risk_cost_eur": round(q.risk.cost, 2),
           "hedging": q.context["strategy selected"], "pricing_date": str(mkt.pricing_date),
           "pricer_version": __version__, "folder": path}
    if client is not None or is_test is not None:
        row.update(client=client or "", is_test="" if is_test is None else str(bool(is_test)).lower(),
                   status="envoyé", won_price="")
    return {path: data}, row


def _csv_safe(value):
    """Neutralise l'injection de formule (tableur) et les retours ligne dans une cellule texte du CSV."""
    if not isinstance(value, str):
        return value
    value = " ".join(value.split())
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def _journal_with(existing: str | None, row: dict) -> bytes:
    """Ajoute une ligne au journal (v1 ou v2). Une ligne v2 sur un journal v1 le migre en v2 (cellules vides)."""
    header = None if not existing else (existing.splitlines()[0].split(",") if existing.strip() else [])
    if header is not None and header not in (COLUMNS, COLUMNS_V2):
        raise ValueError(f"{JOURNAL} existant avec des colonnes inattendues : {header}")
    target = COLUMNS_V2 if "status" in row or header == COLUMNS_V2 else COLUMNS
    extra = set(row) - set(target)
    if extra:
        raise ValueError(f"colonnes inconnues pour le journal : {sorted(extra)}")
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=target, lineterminator="\n")
    if header is None:
        w.writeheader()
    elif header == target:
        out.write(existing if existing.endswith("\n") else existing + "\n")
    else:                                                  # migration v1 → v2 : anciennes lignes conservées
        w.writeheader()
        w.writerows(csv.DictReader(io.StringIO(existing)))
    w.writerow({k: _csv_safe(v) for k, v in row.items()})
    return out.getvalue().encode("utf-8")


def _statuts_with(existing: str | None, event: dict) -> bytes:
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=STATUS_COLUMNS, lineterminator="\n")
    if existing:
        if existing.splitlines()[0].split(",") != STATUS_COLUMNS:
            raise ValueError(f"{STATUTS} existant avec des colonnes inattendues")
        out.write(existing if existing.endswith("\n") else existing + "\n")
    else:
        w.writeheader()
    w.writerow({k: _csv_safe(v) for k, v in event.items()})
    return out.getvalue().encode("utf-8")


def status_event(pricing_id: str, status: str, won_price: float | None = None, note: str = "",
                 now: datetime | None = None) -> dict:
    """Événement de statut validé ; `won_price` (€/MWh) réservé au statut « gagné »."""
    if status not in STATUS_VALUES:
        raise ValueError(f"statut inconnu : {status!r} (attendu : {', '.join(STATUS_VALUES)})")
    if won_price is not None and status != "gagné":
        raise ValueError("prix gagné réservé au statut « gagné »")
    if won_price is not None and not (math.isfinite(won_price) and won_price > 0):
        raise ValueError("prix gagné invalide (nombre fini > 0 attendu)")
    return {"event_at_utc": (now or datetime.now(UTC)).isoformat(timespec="seconds"), "id": pricing_id,
            "status": status, "won_price": "" if won_price is None else won_price, "note": note}


def latest_status(statuts: str | None) -> dict[str, dict]:
    """Dernier événement de chaque pricing (id → ligne) à partir du contenu de statuts.csv."""
    return {r["id"]: r for r in csv.DictReader(io.StringIO(statuts or ""))}


class GitHubArchive:
    def __init__(self, repo: str, token: str, branch: str = "main", http=None):
        self.repo, self.branch = repo, branch
        self.http = http or requests.Session()
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                        "X-GitHub-Api-Version": "2022-11-28"}

    def _call(self, method: str, path: str, ok=(200, 201), **kw):
        r = getattr(self.http, method)(f"{API}/repos/{self.repo}{path}", headers=self.headers, timeout=30, **kw)
        if r.status_code not in ok:
            raise RuntimeError(f"GitHub {method.upper()} {path} : HTTP {r.status_code} — {r.text[:200]}")
        return r

    def _file(self, path: str, ref: str) -> str | None:
        r = self.http.get(f"{API}/repos/{self.repo}/contents/{path}", params={"ref": ref}, timeout=30,
                          headers={**self.headers, "Accept": "application/vnd.github.raw"})
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise RuntimeError(f"GitHub GET /contents/{path} : HTTP {r.status_code} — {r.text[:200]}")
        return r.content.decode("utf-8")

    def _journal(self, ref: str) -> str | None:
        return self._file(JOURNAL, ref)

    def push(self, files: dict[str, bytes], row: dict, message: str) -> Archived:
        commit = self._commit(lambda head: {**files, JOURNAL: _journal_with(self._journal(head), row)}, message)
        return Archived(row["id"], row["folder"], commit,
                        f"https://github.com/{self.repo}/blob/{self.branch}/{row['folder']}")

    def update_status(self, event: dict, message: str) -> str:
        """Ajoute un événement de statut (commit complémentaire) ; l'id doit exister dans le journal."""
        def build(head):
            ids = {r["id"] for r in csv.DictReader(io.StringIO(self._journal(head) or ""))}
            if event["id"] not in ids:
                raise ValueError(f"pricing inconnu dans le journal : {event['id']}")
            return {STATUTS: _statuts_with(self._file(STATUTS, head), event)}
        return self._commit(build, message)

    def _commit(self, build, message: str) -> str:
        """Un commit contenant `build(head)` (chemin → contenu), refait si la branche a bougé entre-temps."""
        for attempt in range(ATTEMPTS):
            if attempt:
                time.sleep(BACKOFF_S * 2 ** (attempt - 1))
            r = self._call("get", f"/git/ref/heads/{self.branch}", ok=(200, 404, 409))
            if r.status_code != 200:
                raise RuntimeError(f"branche {self.branch} introuvable dans {self.repo} : créer le dépôt avec un "
                                   "README (Initialize this repository) pour qu'il ait un premier commit")
            head = r.json()["object"]["sha"]
            base_tree = self._call("get", f"/git/commits/{head}").json()["tree"]["sha"]
            content = build(head)
            tree = []
            for path, data in content.items():
                blob = self._call("post", "/git/blobs",
                                  json={"content": base64.b64encode(data).decode(), "encoding": "base64"}).json()
                tree.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
            new_tree = self._call("post", "/git/trees", json={"base_tree": base_tree, "tree": tree}).json()["sha"]
            commit = self._call("post", "/git/commits",
                                json={"message": message, "tree": new_tree, "parents": [head]}).json()["sha"]
            r = self._call("patch", f"/git/refs/heads/{self.branch}", ok=(200, 422),
                           json={"sha": commit, "force": False})
            if r.status_code == 200:
                return commit
        raise RuntimeError(f"la branche a changé {ATTEMPTS} fois pendant l'archivage : relancer le pricing")


def journal_repo(repo: str | None = None) -> str:
    """Dépôt cible du journal : argument, sinon variable d'environnement PRICER_JOURNAL_REPO ; aucun défaut.

    Le dépôt de code est refusé (ValueError), quelle que soit la casse : le journal y serait public."""
    repo = (repo or os.environ.get(REPO_ENV) or "").strip()
    if repo.count("/") != 1 or not all(repo.split("/")):
        raise ValueError(f"dépôt du journal non configuré : renseigner {REPO_ENV} (« propriétaire/nom », dépôt privé)")
    if repo.lower() == CODE_REPO:
        raise ValueError(f"dépôt du journal refusé : {repo} est le dépôt de code, public ; renseigner {REPO_ENV} "
                         "avec un dépôt privé dédié")
    return repo


def archive_to_github(mkt: Market, q: Quote, label: str, repo: str | None, token: str, http=None, *,
                      client: str | None = None, is_test: bool | None = None) -> Archived:
    repo = journal_repo(repo)
    files, row = pricing_files(mkt, q, label, client=client, is_test=is_test)
    msg = f"Pricing {row['id']} : {q.product.name} — {q.price:,.2f} €/MWh"
    return GitHubArchive(repo, token, http=http).push(files, row, msg)


def update_status(pricing_id: str, status: str, repo: str | None, token: str, won_price: float | None = None,
                  note: str = "", http=None) -> str:
    """Enregistre le statut commercial d'un pricing du journal (gagné/perdu/expiré) ; renvoie le SHA du commit."""
    event = status_event(pricing_id, status, won_price, note)
    return GitHubArchive(journal_repo(repo), token, http=http).update_status(event, f"Statut {pricing_id} : {status}")
