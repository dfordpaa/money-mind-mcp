"""Build schema `graph`: companies, sectors and supply-chain edges. A rebuild takes seconds and does not touch the
big load, so it can be rerun whenever the CSV inputs change.

Sources (all saved files, nothing fetched here):
  NSE sector    explore.index_constituent.industry (Nifty lists: one industry per company)
  US sector     SEC submissions files: SIC code and description (one SIC per company)
  extra sectors /data/graph_sectors.csv  columns: symbol, venue, sector, source, note   (a company can have many rows)
  supply links  /data/graph_edges.csv    columns: supplier, customer, relation, source, note
                supplier and customer are names or tickers written as NSE:SYMBOL or US:TICKER; anything else
                becomes an external stub node. There is no automatic source for supplier and customer links:
                an edge exists only if a row says so and names its source.
"""
from __future__ import annotations

import csv
import json
import os
import re
from pathlib import Path
from typing import Any

import psycopg

DATA = Path(os.environ.get("DATA_DIR", "/data"))

DDL = """
DROP SCHEMA IF EXISTS graph CASCADE;
CREATE SCHEMA graph;
CREATE TABLE graph.company (
    node_id text PRIMARY KEY, venue text NOT NULL, ticker text, name text, isin text, cik bigint,
    instrument_id bigint, external boolean NOT NULL DEFAULT false);
CREATE TABLE graph.sector (sector_id text PRIMARY KEY, scheme text NOT NULL, label text NOT NULL);
CREATE TABLE graph.company_sector (
    node_id text NOT NULL REFERENCES graph.company, sector_id text NOT NULL REFERENCES graph.sector,
    basis text NOT NULL, source text NOT NULL, note text, PRIMARY KEY (node_id, sector_id));
CREATE TABLE graph.edge (
    edge_id serial PRIMARY KEY, src text NOT NULL REFERENCES graph.company, dst text NOT NULL REFERENCES graph.company,
    relation text NOT NULL, source text NOT NULL, note text);
CREATE INDEX edge_src ON graph.edge (src); CREATE INDEX edge_dst ON graph.edge (dst);
"""


def _rows(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    text = path.read_bytes().decode("utf-8-sig", errors="replace")
    return [{(k or "").strip(): (v or "").strip() for k, v in r.items()} for r in csv.DictReader(text.splitlines())
            if any((v or "").strip() for v in r.values())]


def _ensure_company(cur: Any, node: str, ref: dict[str, str]) -> str:
    """Return the node_id for NSE:SYM or US:TICKER if known, else create an external stub named by the text."""
    m = re.match(r"^(NSE|US):(.+)$", node.strip(), re.I)
    if m:
        nid = f"{m.group(1).upper()}:{m.group(2).upper()}"
        if cur.execute("SELECT 1 FROM graph.company WHERE node_id = %s", (nid,)).fetchone():
            return nid
        cur.execute("INSERT INTO graph.company (node_id, venue, ticker, name, external) VALUES (%s, %s, %s, %s, true)",
                    (nid, m.group(1).upper(), m.group(2).upper(), m.group(2).upper()))
        return nid
    nid = "EXT:" + node.strip()
    cur.execute("INSERT INTO graph.company (node_id, venue, name, external) VALUES (%s, 'EXT', %s, true) "
                "ON CONFLICT DO NOTHING", (nid, node.strip()))
    return nid


def main() -> None:
    env = os.environ
    with psycopg.connect(host=env.get("PGHOST", "mm-postgres"), dbname=env.get("PGDATABASE", "mm_local"),
                         user="postgres", password=env["MM_PG_ADMIN_PASSWORD"], autocommit=False) as conn:
        cur = conn.cursor()
        cur.execute(DDL)
        # NSE companies and sectors from the saved Nifty lists
        cur.execute("""
            INSERT INTO graph.company (node_id, venue, ticker, name, isin, instrument_id)
            SELECT 'NSE:' || c.symbol, 'NSE', c.symbol, min(c.company), min(c.isin),
                   (SELECT i.instrument_id FROM pit.instrument i JOIN pit.instrument_ticker tk USING (instrument_id)
                    WHERE i.venue = 'NSE' AND tk.ticker = c.symbol ORDER BY tk.valid_to NULLS FIRST LIMIT 1)
            FROM explore.index_constituent c GROUP BY c.symbol""")
        cur.execute("""
            INSERT INTO graph.sector SELECT DISTINCT 'NSE:' || industry, 'nse_industry', industry
            FROM explore.index_constituent WHERE industry IS NOT NULL AND industry <> ''""")
        cur.execute("""
            INSERT INTO graph.company_sector
            SELECT DISTINCT 'NSE:' || symbol, 'NSE:' || industry, 'index_industry', 'nse index list', NULL
            FROM explore.index_constituent WHERE industry IS NOT NULL AND industry <> ''""")
        # US companies and SIC sectors from saved SEC submissions
        for p in sorted((DATA / "sec").glob("submissions_CIK*.json")):
            try:
                j = json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            tickers = j.get("tickers") or []
            if not tickers:
                continue
            t = tickers[0].upper()
            nid = f"US:{t}"
            cur.execute("""
                INSERT INTO graph.company (node_id, venue, ticker, name, cik, instrument_id)
                VALUES (%s, 'US', %s, %s, %s, (SELECT i.instrument_id FROM pit.instrument i
                        JOIN pit.instrument_ticker tk USING (instrument_id) WHERE i.venue = 'US' AND tk.ticker = %s
                        ORDER BY tk.valid_to NULLS FIRST LIMIT 1)) ON CONFLICT DO NOTHING""",
                        (nid, t, j.get("name"), int(j["cik"]) if str(j.get("cik", "")).isdigit() else None, t))
            if j.get("sicDescription"):
                sid = f"SIC:{j['sicDescription']}"
                cur.execute("INSERT INTO graph.sector VALUES (%s, 'sec_sic', %s) ON CONFLICT DO NOTHING",
                            (sid, j["sicDescription"]))
                cur.execute("INSERT INTO graph.company_sector VALUES (%s, %s, 'sic_primary', 'sec submissions', %s) "
                            "ON CONFLICT DO NOTHING", (nid, sid, f"SIC {j.get('sic')}"))
        # extra sector tags: lets a company sit in more than one sector, with its source
        for r in _rows(DATA / "graph_sectors.csv"):
            nid = _ensure_company(cur, f"{r.get('venue', 'NSE')}:{r['symbol']}", r)
            sid = f"MANUAL:{r['sector']}"
            cur.execute("INSERT INTO graph.sector VALUES (%s, 'manual', %s) ON CONFLICT DO NOTHING", (sid, r["sector"]))
            cur.execute("INSERT INTO graph.company_sector VALUES (%s, %s, 'manual', %s, %s) ON CONFLICT DO NOTHING",
                        (nid, sid, r.get("source") or "unspecified", r.get("note")))
        # supply links: only what a source row states
        n_edges = 0
        for r in _rows(DATA / "graph_edges.csv"):
            if not r.get("supplier") or not r.get("customer") or not r.get("source"):
                continue   # an edge with no named source is not recorded
            a, b = _ensure_company(cur, r["supplier"], r), _ensure_company(cur, r["customer"], r)
            cur.execute("INSERT INTO graph.edge (src, dst, relation, source, note) VALUES (%s, %s, %s, %s, %s)",
                        (a, b, r.get("relation") or "supplies", r["source"], r.get("note")))
            n_edges += 1
        cur.execute("GRANT USAGE ON SCHEMA graph TO mm_reader, mm_builder")
        cur.execute("GRANT SELECT ON ALL TABLES IN SCHEMA graph TO mm_reader, mm_builder")
        conn.commit()
        for t in ("company", "sector", "company_sector", "edge"):
            print(f"graph.{t}: {cur.execute(f'SELECT count(*) FROM graph.{t}').fetchone()[0]}")
        print(f"edges read from graph_edges.csv: {n_edges}")


if __name__ == "__main__":
    main()
