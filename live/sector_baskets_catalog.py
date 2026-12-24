"""Expanded sector / basket catalog for the daily signal email.

Builds the merged ``SECTORS`` dict used by ``sector_trend_signals``:
existing thematic sleeves + GICS / Canada / benchmark baskets from the
2026-12-07 potions-prompt, with cross-basket ticker dedupe (first listed
wins) and hard drops for known-dead Yahoo symbols.
"""

from __future__ import annotations

from typing import Dict, List, Sequence, Tuple

NameRow = Tuple[str, str, float]

# Hard drops — fail Yahoo or have no usable history; never count as HOLD.
DROP = {"HES", "CTRA", "BMWYY", "MEG.TO"}

# New baskets from potions-prompt (display label → tickers). Order = primary.
BASKETS_NEW: Dict[str, List[str]] = {
    # ---------- US (GICS gaps) ----------
    "US Financials - banks/brokers": ["JPM", "BAC", "WFC", "C", "GS", "MS", "SCHW", "BLK"],
    "US Financials - payments/insurers": ["V", "MA", "BRK-B", "AXP", "PGR", "CB", "MET", "AIG"],
    "US Health care - large cap": ["LLY", "JNJ", "ABBV", "UNH", "MRK", "PFE", "TMO", "ABT", "ISRG", "AMGN"],
    "US Communication services": ["GOOGL", "META", "NFLX", "DIS", "TMUS", "VZ", "T", "CMCSA"],
    "US Industrials / defense": ["GE", "CAT", "RTX", "LMT", "NOC", "HON", "DE", "UNP", "BA", "ETN"],
    "US Consumer staples": ["WMT", "COST", "PG", "KO", "PEP", "PM", "MDLZ", "CL", "MO"],
    "US Consumer discretionary ex-autos": ["AMZN", "HD", "MCD", "NKE", "SBUX", "LOW", "BKNG", "TJX"],
    "US Utilities / AI power": ["NEE", "SO", "DUK", "CEG", "VST", "AEP", "D", "SRE"],
    "US Materials / miners": ["LIN", "FCX", "NEM", "NUE", "SHW", "APD", "SCCO", "DOW"],
    "US Real estate": ["PLD", "AMT", "EQIX", "O", "PSA", "WELL", "SPG", "CCI"],
    "US Semiconductors": ["NVDA", "AVGO", "AMD", "TSM", "MU", "QCOM", "AMAT", "LRCX", "KLAC", "ASML", "TXN", "INTC"],
    "US Homebuilders": ["DHI", "LEN", "PHM", "NVR", "TOL"],
    "Gold & silver miners": ["NEM", "GOLD", "AEM", "WPM", "FNV", "KGC", "PAAS", "HL"],
    # ---------- Canada (TSX) ----------
    "CA Banks": ["RY.TO", "TD.TO", "BMO.TO", "BNS.TO", "CM.TO", "NA.TO"],
    "CA Insurers": ["MFC.TO", "SLF.TO", "GWO.TO", "IFC.TO", "FFH.TO"],
    "CA Asset managers": ["BN.TO", "BAM.TO", "POW.TO", "IGM.TO", "ONEX.TO"],
    "CA Pipelines / midstream": ["ENB.TO", "TRP.TO", "PPL.TO", "KEY.TO", "GEI.TO"],
    "CA Energy producers": ["CNQ.TO", "SU.TO", "CVE.TO", "IMO.TO", "TOU.TO", "ARX.TO", "MEG.TO", "WCP.TO"],
    "CA Gold & precious": ["AEM.TO", "ABX.TO", "WPM.TO", "FNV.TO", "K.TO", "AGI.TO", "OR.TO", "EDV.TO"],
    "CA Base metals": ["FM.TO", "TECK-B.TO", "HBM.TO", "LUN.TO", "CS.TO"],
    "CA Uranium / energy transition": ["CCO.TO", "NXE.TO", "DML.TO", "URC.TO"],
    "CA Tech / AI": ["SHOP.TO", "CSU.TO", "OTEX.TO", "GIB-A.TO", "CLS.TO", "KXS.TO", "DSG.TO", "LSPD.TO"],
    "CA Industrials / rails": ["CNR.TO", "CP.TO", "WCN.TO", "TFII.TO", "WSP.TO", "CAE.TO", "STN.TO"],
    "CA Utilities": ["FTS.TO", "EMA.TO", "H.TO", "AQN.TO", "CU.TO", "NPI.TO"],
    "CA Telecom": ["T.TO", "BCE.TO", "RCI-B.TO", "QBR-B.TO"],
    "CA Real estate (REITs)": ["REI-UN.TO", "CAR-UN.TO", "GRT-UN.TO", "AP-UN.TO", "SRU-UN.TO", "CHP-UN.TO"],
    "CA Consumer / grocers": ["ATD.TO", "L.TO", "MRU.TO", "QSR.TO", "DOL.TO", "GIL.TO", "EMP-A.TO"],
    "TSX 60 core": [
        "RY.TO", "TD.TO", "SHOP.TO", "ENB.TO", "BN.TO", "CNQ.TO", "CP.TO", "CNR.TO", "BMO.TO", "CSU.TO",
        "BNS.TO", "ATD.TO", "TRP.TO", "CM.TO", "SU.TO", "MFC.TO", "AEM.TO", "WCN.TO", "NA.TO", "ABX.TO",
    ],
    # ---------- Cross-asset benchmarks ----------
    "Sector ETFs (US)": ["XLK", "XLF", "XLV", "XLE", "XLI", "XLU", "XLC", "XLY", "XLP", "XLB", "XLRE"],
    "Index / breadth": ["SPY", "QQQ", "IWM", "RSP", "XIU.TO", "XIC.TO", "XEG.TO", "XFN.TO"],
    "Rates / credit": ["TLT", "IEF", "SHY", "HYG", "LQD", "XBB.TO"],
    "FX / commodities": ["DX-Y.NYB", "CAD=X", "JPY=X", "GC=F", "SI=F", "HG=F", "CL=F", "NG=F"],
}

# Stable keys for hubs / CLI
LABEL_TO_KEY: Dict[str, str] = {
    "US Financials - banks/brokers": "us_fin_banks",
    "US Financials - payments/insurers": "us_fin_payments",
    "US Health care - large cap": "us_healthcare",
    "US Communication services": "us_comms",
    "US Industrials / defense": "us_industrials",
    "US Consumer staples": "us_staples",
    "US Consumer discretionary ex-autos": "us_discretionary",
    "US Utilities / AI power": "us_utilities",
    "US Materials / miners": "us_materials",
    "US Real estate": "us_realestate",
    "US Semiconductors": "us_semis",
    "US Homebuilders": "us_homebuilders",
    "Gold & silver miners": "gold_silver_miners",
    "CA Banks": "ca_banks",
    "CA Insurers": "ca_insurers",
    "CA Asset managers": "ca_asset_mgrs",
    "CA Pipelines / midstream": "ca_pipelines",
    "CA Energy producers": "ca_energy",
    "CA Gold & precious": "ca_gold",
    "CA Base metals": "ca_basemetals",
    "CA Uranium / energy transition": "ca_uranium",
    "CA Tech / AI": "ca_tech",
    "CA Industrials / rails": "ca_industrials",
    "CA Utilities": "ca_utilities",
    "CA Telecom": "ca_telecom",
    "CA Real estate (REITs)": "ca_reits",
    "CA Consumer / grocers": "ca_consumer",
    "TSX 60 core": "tsx60",
    "Sector ETFs (US)": "etf_sectors",
    "Index / breadth": "etf_index",
    "Rates / credit": "etf_rates",
    "FX / commodities": "fx_commodities",
}

# Legacy thematic sleeves kept alongside the new book (crypto always retained).
LEGACY: Dict[str, Dict[str, object]] = {
    "tech": {
        "label": "Technology (mega/large cap)",
        "names": [
            ("NVDA", "NVIDIA", 4200.0),
            ("AAPL", "Apple", 3600.0),
            ("MSFT", "Microsoft", 3500.0),
            ("GOOGL", "Alphabet", 2600.0),
            ("AMZN", "Amazon", 2300.0),
            ("META", "Meta Platforms", 1600.0),
            ("AVGO", "Broadcom", 1200.0),
            ("TSLA", "Tesla", 1100.0),
            ("ORCL", "Oracle", 650.0),
            ("AMD", "Advanced Micro Devices", 380.0),
            ("QCOM", "Qualcomm", 220.0),
            ("CSCO", "Cisco", 270.0),
            ("ADBE", "Adobe", 240.0),
            ("TXN", "Texas Instruments", 190.0),
            ("IBM", "IBM", 210.0),
            ("AMAT", "Applied Materials", 180.0),
            ("MU", "Micron", 170.0),
            ("INTC", "Intel", 110.0),
        ],
    },
    "saas": {
        "label": "SaaS / cloud software",
        "names": [
            ("CRM", "Salesforce", 300.0),
            ("NOW", "ServiceNow", 230.0),
            ("INTU", "Intuit", 200.0),
            ("ADBE", "Adobe", 240.0),
            ("PANW", "Palo Alto Networks", 140.0),
            ("SHOP", "Shopify", 160.0),
            ("SNOW", "Snowflake", 75.0),
            ("WDAY", "Workday", 70.0),
            ("DDOG", "Datadog", 55.0),
            ("CRWD", "CrowdStrike", 110.0),
            ("ZS", "Zscaler", 45.0),
            ("NET", "Cloudflare", 55.0),
            ("HUBS", "HubSpot", 35.0),
            ("TEAM", "Atlassian", 55.0),
            ("MDB", "MongoDB", 25.0),
            ("OKTA", "Okta", 18.0),
            ("DOCU", "Docusign", 18.0),
            ("TWLO", "Twilio", 18.0),
        ],
    },
    "petroleum": {
        "label": "Petroleum / oil & gas",
        "names": [
            ("XOM", "Exxon Mobil", 520.0),
            ("CVX", "Chevron", 300.0),
            ("COP", "ConocoPhillips", 140.0),
            ("SLB", "Schlumberger", 60.0),
            ("EOG", "EOG Resources", 70.0),
            ("MPC", "Marathon Petroleum", 55.0),
            ("PSX", "Phillips 66", 55.0),
            ("VLO", "Valero Energy", 45.0),
            ("OXY", "Occidental", 45.0),
            ("WMB", "Williams", 65.0),
            ("OKE", "ONEOK", 55.0),
            ("DVN", "Devon Energy", 25.0),
            ("HAL", "Halliburton", 25.0),
            ("BKR", "Baker Hughes", 45.0),
            ("FANG", "Diamondback Energy", 50.0),
            ("KMI", "Kinder Morgan", 60.0),
        ],
    },
    "auto": {
        "label": "Motor industry (auto OEMs)",
        "names": [
            ("TSLA", "Tesla", 1100.0),
            ("TM", "Toyota (ADR)", 280.0),
            ("RACE", "Ferrari", 95.0),
            ("GM", "General Motors", 60.0),
            ("F", "Ford", 50.0),
            ("HMC", "Honda (ADR)", 50.0),
            ("STLA", "Stellantis", 55.0),
            ("VWAGY", "Volkswagen (ADR)", 70.0),
            ("MBGYY", "Mercedes-Benz (ADR)", 65.0),
            ("LI", "Li Auto", 25.0),
            ("RIVN", "Rivian", 18.0),
            ("LCID", "Lucid", 8.0),
            ("NIO", "NIO", 12.0),
            ("XPEV", "XPeng", 15.0),
            ("PSNY", "Polestar", 5.0),
        ],
    },
    "ai_saas": {
        "label": "AI-specific SaaS",
        "names": [
            ("PLTR", "Palantir", 420.0),
            ("CRWD", "CrowdStrike", 110.0),
            ("PANW", "Palo Alto Networks", 140.0),
            ("NOW", "ServiceNow", 230.0),
            ("DDOG", "Datadog", 55.0),
            ("SNOW", "Snowflake", 75.0),
            ("MDB", "MongoDB", 25.0),
            ("AI", "C3.ai", 4.0),
            ("PATH", "UiPath", 8.0),
            ("GTLB", "GitLab", 10.0),
            ("S", "SentinelOne", 8.0),
            ("DT", "Dynatrace", 16.0),
            ("ESTC", "Elastic", 10.0),
            ("ZS", "Zscaler", 45.0),
            ("SOUN", "SoundHound AI", 6.0),
            ("BBAI", "BigBear.ai", 2.0),
            ("DUOL", "Duolingo", 16.0),
            ("APP", "AppLovin", 180.0),
        ],
    },
    "ai_crypto_infra": {
        "label": "AI / crypto infrastructure",
        "names": [
            ("NVDA", "NVIDIA", 4200.0),
            ("AVGO", "Broadcom", 1200.0),
            ("AMD", "Advanced Micro Devices", 380.0),
            ("TSM", "TSMC (ADR)", 1100.0),
            ("ARM", "Arm Holdings", 160.0),
            ("MU", "Micron", 170.0),
            ("SMCI", "Super Micro", 30.0),
            ("COIN", "Coinbase", 90.0),
            ("MSTR", "MicroStrategy", 90.0),
            ("MARA", "MARA Holdings", 8.0),
            ("RIOT", "Riot Platforms", 6.0),
            ("CLSK", "CleanSpark", 5.0),
            ("CORZ", "Core Scientific", 6.0),
            ("IREN", "IREN", 6.0),
            ("WULF", "TeraWulf", 4.0),
            ("CIFR", "Cipher Mining", 4.0),
            ("HOOD", "Robinhood", 90.0),
        ],
    },
    "crypto": {
        "label": "Crypto (spot)",
        "names": [
            ("BTC-USD", "Bitcoin", 1800.0),
            ("ETH-USD", "Ethereum", 400.0),
            ("BNB-USD", "BNB", 90.0),
            ("SOL-USD", "Solana", 80.0),
            ("XRP-USD", "XRP", 70.0),
            ("TRX-USD", "TRON", 25.0),
            ("DOGE-USD", "Dogecoin", 25.0),
            ("TON-USD", "Toncoin", 15.0),
            ("ADA-USD", "Cardano", 18.0),
            ("AVAX-USD", "Avalanche", 12.0),
            ("LINK-USD", "Chainlink", 12.0),
            ("BCH-USD", "Bitcoin Cash", 10.0),
            ("LTC-USD", "Litecoin", 8.0),
            ("DOT-USD", "Polkadot", 6.0),
            ("NEAR-USD", "NEAR", 5.0),
            ("ATOM-USD", "Cosmos", 4.0),
        ],
    },
}


def _slug_rows(tickers: Sequence[str]) -> List[NameRow]:
    rows: List[NameRow] = []
    for t in tickers:
        t = str(t).strip()
        if not t or t in DROP:
            continue
        rows.append((t, t, 1.0))
    return rows


def build_sectors() -> Dict[str, Dict[str, object]]:
    """Merge new + legacy baskets; dedupe tickers (PRIMARY_ORDER wins).

    Primary order: BASKETS_NEW listed order, then legacy thematic sleeves
    (tech → … → ai_crypto_infra). Crypto is last in the merge but its
    tickers are unique (-USD), so the crypto sleeve stays intact.
    """
    ordered: List[Tuple[str, str, List[NameRow]]] = []
    for label, tickers in BASKETS_NEW.items():
        key = LABEL_TO_KEY[label]
        ordered.append((key, label, _slug_rows(tickers)))
    for key, meta in LEGACY.items():
        if key == "crypto":
            continue  # append crypto last, untouched by equity dedupe intent
        ordered.append((key, str(meta["label"]), list(meta["names"])))  # type: ignore[arg-type]
    # crypto always retained in full
    crypto = LEGACY["crypto"]
    ordered.append(("crypto", str(crypto["label"]), list(crypto["names"])))  # type: ignore[arg-type]

    seen = set()
    out: Dict[str, Dict[str, object]] = {}
    for key, label, names in ordered:
        kept: List[NameRow] = []
        for ticker, name, mcap in names:
            if ticker in DROP:
                continue
            if ticker in seen:
                continue
            seen.add(ticker)
            kept.append((ticker, name, float(mcap)))
        if not kept:
            continue
        out[key] = {"label": label, "names": kept}
    return out


# Module-level SECTORS for importers that expect a ready dict
SECTORS = build_sectors()
