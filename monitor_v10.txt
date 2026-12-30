import argparse
import csv
import html
import json
import os
import statistics
import sys
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

try:
    from zoneinfo import ZoneInfo

    CARACAS_TZ = ZoneInfo("America/Caracas")
except Exception:
    CARACAS_TZ = timezone(timedelta(hours=-4))

BINANCE_P2P_URL = "https://p2p.binance.com/bapi/c2c/v2/friendly/c2c/adv/search"
BINANCE_AD_URL = "https://c2c.binance.com/en/adv?code={adv_no}"

DATA_DIR = Path("data")
CSV_PATH = DATA_DIR / "historico_p2p.csv"
STATE_PATH = DATA_DIR / "state.json"

SEP = "────────────────────────"
MESES_ES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

CSV_FIELDS = [
    "timestamp_utc",
    "timestamp_vet",
    "p2p_buy_mediana",
    "p2p_sell_mediana",
    "spread_p2p_pct",
    "monto_bs",
    "pay_types",
    "n_ads_buy",
    "n_ads_sell",
    "mejor_compra_anunciante",
    "mejor_compra_adv_no",
    "mejor_venta_anunciante",
    "mejor_venta_adv_no",
]


def env_float(name: str, default: Optional[float]) -> Optional[float]:
    raw = os.getenv(name, "").strip()
    if raw == "":
        return default
    return float(raw)


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if raw == "":
        return default
    return int(raw)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if raw == "":
        return default
    return raw in {"1", "true", "yes", "si", "sí", "on"}


def parse_hhmm(raw: str, default: str) -> dt_time:
    valor = (raw or default).strip()
    partes = valor.split(":")
    return dt_time(int(partes[0]), int(partes[1]))


def fecha_corta_vet(dt: datetime) -> str:
    mes = MESES_ES[dt.month - 1]
    return f"{dt.day:02d} {mes} {dt.year} · {dt.strftime('%H:%M')} VET"


def barra_percentil(p: Optional[float], ancho: int = 10) -> str:
    if p is None:
        return "░" * ancho
    clamped = max(0.0, min(100.0, float(p)))
    llenos = int(round((clamped / 100.0) * ancho))
    if clamped == 0.0:
        llenos = 1  # marcador visible en el piso
    return ("█" * llenos) + ("░" * (ancho - llenos))


def bancos_corto(pay_types: List[str]) -> str:
    if not pay_types:
        return "Todos"
    mapa = {
        "PagoMovil": "Pago Móvil",
        "BancoDeVenezuela": "BDV",
    }
    return " · ".join(mapa.get(p, p) for p in pay_types)


def cargar_config() -> Dict[str, Any]:
    pay_types_raw = os.getenv("PAY_TYPES", "PagoMovil,BancoDeVenezuela").strip()
    pay_types = [p.strip() for p in pay_types_raw.split(",") if p.strip()]
    publisher_type = os.getenv("PUBLISHER_TYPE", "merchant").strip() or None

    return {
        "telegram_token": os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_chat_id": os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        "monto_bs": env_int("MONTO_BS", 10000),
        "pay_types": pay_types,
        "publisher_type": publisher_type,
        "min_finish_rate": env_float("MIN_FINISH_RATE", 0.95) or 0.95,
        "min_month_orders": env_int("MIN_MONTH_ORDERS", 30),
        "min_usdt_available": env_float("MIN_USDT_AVAILABLE", 50.0) or 0.0,
        "mi_precio_compra": env_float("MI_PRECIO_COMPRA", None),
        "top_n_ads": env_int("TOP_N_ADS", 5),
        "window_days": env_int("WINDOW_DAYS", 3),
        "min_samples": env_int("MIN_SAMPLES_FOR_STATS", 12),
        # COMPRA (USDT barato)
        "percentil_compra": env_float("PERCENTIL_COMPRA", 15.0) or 15.0,
        "zscore_compra": env_float("ZSCORE_COMPRA", -1.5) or -1.5,
        "precio_compra_objetivo": env_float("PRECIO_COMPRA_OBJETIVO", None),
        # VENTA (USDT caro)
        "percentil_venta": env_float("PERCENTIL_VENTA", 85.0) or 85.0,
        "zscore_venta": env_float("ZSCORE_VENTA", 1.5) or 1.5,
        "precio_venta_objetivo": env_float("PRECIO_VENTA_OBJETIVO", None),
        # Detector intradiario
        "intraday_hours": env_int("INTRADAY_HOURS", 6),
        "intraday_drop_pct": env_float("INTRADAY_DROP_PCT", 1.5) or 1.5,
        "intraday_rise_pct": env_float("INTRADAY_RISE_PCT", 1.5) or 1.5,
        # Filtro de spread sano y horario operativo (VET)
        "max_spread_pct": env_float("MAX_SPREAD_PCT", 3.5) or 3.5,
        "alert_start_vet": parse_hhmm(os.getenv("ALERT_START_VET", ""), "07:30"),
        "alert_end_vet": parse_hhmm(os.getenv("ALERT_END_VET", ""), "22:30"),
        # Anti-spam y resumen periódico
        "cooldown_minutes": env_int("COOLDOWN_MINUTES", 180),
        "heartbeat_hours": env_int("HEARTBEAT_HOURS", 24),
        "retention_days": env_int("RETENTION_DAYS", 60),
        "dry_run": env_bool("DRY_RUN", False),
    }


def en_horario_alertas(now_vet: datetime, inicio: dt_time, fin: dt_time) -> bool:
    hora = now_vet.time().replace(tzinfo=None)
    if inicio <= fin:
        return inicio <= hora <= fin
    return hora >= inicio or hora <= fin


def headers_binance() -> Dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
    }


def consultar_p2p(
    trade_type: str,
    monto_bs: int,
    pay_types: List[str],
    publisher_type: Optional[str],
    min_finish_rate: float,
    min_month_orders: int,
    min_usdt_available: float,
    top_n_ads: int,
    rows: int = 20,
) -> Dict[str, Any]:
    """Consulta anuncios de Binance P2P para USDT/VES y devuelve mediana y mejor anuncio."""
    payload: Dict[str, Any] = {
        "fiat": "VES",
        "page": 1,
        "rows": rows,
        "tradeType": trade_type,
        "asset": "USDT",
        "countries": [],
        "proMerchantAds": False,
        "shieldMerchantAds": False,
        "payTypes": pay_types,
        "transAmount": str(monto_bs) if monto_bs > 0 else "",
    }
    if publisher_type:
        payload["publisherType"] = publisher_type

    resp = requests.post(
        BINANCE_P2P_URL, json=payload, headers=headers_binance(), timeout=20
    )
    resp.raise_for_status()
    data = resp.json().get("data") or []

    filtrados = []
    for item in data:
        adv = item.get("adv") or {}
        advertiser = item.get("advertiser") or {}
        finish_rate = float(advertiser.get("monthFinishRate") or 0.0)
        order_count = int(advertiser.get("monthOrderCount") or 0)
        disponible = float(adv.get("tradableQuantity") or 0.0)
        if (
            finish_rate >= min_finish_rate
            and order_count >= min_month_orders
            and disponible >= min_usdt_available
        ):
            filtrados.append(
                {
                    "price": float(adv["price"]),
                    "adv_no": str(adv["advNo"]),
                    "available_usdt": disponible,
                    "nick": str(advertiser.get("nickName") or "Comerciante"),
                    "finish_rate": finish_rate,
                    "order_count": order_count,
                    "pay_methods": [
                        m.get("identifier") or m.get("payType") or ""
                        for m in (adv.get("tradeMethods") or [])
                    ],
                }
            )

    if not filtrados:
        raise RuntimeError(
            f"No se encontraron anuncios válidos para {trade_type} "
            f"(monto={monto_bs} Bs., filtros={pay_types})."
        )

    filtrados.sort(key=lambda x: x["price"], reverse=(trade_type == "SELL"))
    top = filtrados[:top_n_ads]
    mediana = statistics.median([x["price"] for x in top])

    return {
        "mediana": round(mediana, 4),
        "n_ads": len(filtrados),
        "mejor": top[0],
        "top": top,
    }


def listar_pay_types(monto_bs: int) -> None:
    payload = {
        "fiat": "VES",
        "page": 1,
        "rows": 20,
        "tradeType": "BUY",
        "asset": "USDT",
        "countries": [],
        "proMerchantAds": False,
        "shieldMerchantAds": False,
        "payTypes": [],
        "transAmount": str(monto_bs) if monto_bs > 0 else "",
    }
    resp = requests.post(
        BINANCE_P2P_URL, json=payload, headers=headers_binance(), timeout=20
    )
    resp.raise_for_status()
    data = resp.json().get("data") or []

    vistos: Dict[str, str] = {}
    for item in data:
        for m in (item.get("adv") or {}).get("tradeMethods") or []:
            ident = m.get("identifier") or m.get("payType") or ""
            nombre = m.get("tradeMethodName") or m.get("tradeMethodShortName") or ident
            if ident:
                vistos[ident] = nombre

    print("Métodos de pago detectados en Binance P2P (USDT/VES):")
    for ident, nombre in sorted(vistos.items()):
        print(f"  - {ident}  ({nombre})")


def leer_historico(retention_days: int) -> List[Dict[str, str]]:
    if not CSV_PATH.exists():
        return []
    limite = datetime.now(timezone.utc) - timedelta(days=retention_days)
    filas: List[Dict[str, str]] = []
    with CSV_PATH.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            try:
                ts = datetime.fromisoformat(row["timestamp_utc"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= limite:
                    filas.append({k: str(row.get(k, "") or "") for k in CSV_FIELDS})
            except Exception:
                continue
    return filas


def guardar_historico(filas: List[Dict[str, str]], nueva_fila: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    serializada = {k: str(nueva_fila.get(k, "")) for k in CSV_FIELDS}
    filas.append(serializada)
    with CSV_PATH.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(filas)


def cargar_estado() -> Dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def guardar_estado(estado: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(estado, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def extraer_serie(
    filas: List[Dict[str, str]], columna: str, desde_utc: datetime
) -> List[float]:
    valores: List[float] = []
    for row in filas:
        try:
            ts = datetime.fromisoformat(row["timestamp_utc"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            raw_val = row.get(columna, "").strip()
            if ts >= desde_utc and raw_val != "":
                valores.append(float(raw_val))
        except Exception:
            continue
    return valores


def calcular_estadisticas(
    filas: List[Dict[str, str]],
    columna: str,
    valor_actual: float,
    window_days: int,
    intraday_hours: int,
    now_utc: datetime,
) -> Dict[str, Any]:
    valores = extraer_serie(filas, columna, now_utc - timedelta(days=window_days))
    intraday = extraer_serie(filas, columna, now_utc - timedelta(hours=intraday_hours))

    n = len(valores)
    if n == 0:
        base: Dict[str, Any] = {
            "n": 0,
            "media": None,
            "std": None,
            "min": None,
            "max": None,
            "zscore": None,
            "percentil": None,
        }
    else:
        media = statistics.mean(valores)
        std = statistics.stdev(valores) if n >= 2 else 0.0
        zscore = (valor_actual - media) / std if std > 1e-6 else 0.0
        menores_o_iguales = sum(1 for v in valores if v <= valor_actual)
        percentil = (menores_o_iguales / n) * 100.0
        base = {
            "n": n,
            "media": round(media, 2),
            "std": round(std, 2),
            "min": round(min(valores), 2),
            "max": round(max(valores), 2),
            "zscore": round(zscore, 2),
            "percentil": round(percentil, 1),
        }

    n_intra = len(intraday)
    if n_intra >= 3:
        max_intra = max(intraday)
        min_intra = min(intraday)
        drop_pct = ((max_intra - valor_actual) / max_intra) * 100.0 if max_intra > 0 else 0.0
        rise_pct = ((valor_actual - min_intra) / min_intra) * 100.0 if min_intra > 0 else 0.0
        base.update(
            {
                "n_intraday": n_intra,
                "max_intraday": round(max_intra, 2),
                "min_intraday": round(min_intra, 2),
                "drop_intraday_pct": round(drop_pct, 2),
                "rise_intraday_pct": round(rise_pct, 2),
            }
        )
    else:
        base.update(
            {
                "n_intraday": n_intra,
                "max_intraday": None,
                "min_intraday": None,
                "drop_intraday_pct": None,
                "rise_intraday_pct": None,
            }
        )

    return base


def evaluar_compra_barata(
    precio_buy: float, stats_buy: Dict[str, Any], cfg: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    razones: List[str] = []

    objetivo = cfg["precio_compra_objetivo"]
    if objetivo is not None and precio_buy <= objetivo:
        razones.append(f"≤ objetivo ({objetivo:,.2f} Bs.)")

    if (
        stats_buy["drop_intraday_pct"] is not None
        and stats_buy["drop_intraday_pct"] >= cfg["intraday_drop_pct"]
    ):
        razones.append(
            f"-{stats_buy['drop_intraday_pct']:.2f}% en {cfg['intraday_hours']}h"
        )

    if stats_buy["n"] >= cfg["min_samples"]:
        if stats_buy["percentil"] <= cfg["percentil_compra"]:
            razones.append(f"P{stats_buy['percentil']:.0f} ≤ P{cfg['percentil_compra']:.0f}")
        if stats_buy["zscore"] <= cfg["zscore_compra"]:
            razones.append(f"Z {stats_buy['zscore']:+.2f} ≤ {cfg['zscore_compra']:+.2f}")

    return bool(razones), razones


def evaluar_venta_cara(
    precio_sell: float, stats_sell: Dict[str, Any], cfg: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    razones: List[str] = []

    objetivo = cfg["precio_venta_objetivo"]
    if objetivo is not None and precio_sell >= objetivo:
        razones.append(f"≥ objetivo ({objetivo:,.2f} Bs.)")

    if (
        stats_sell["rise_intraday_pct"] is not None
        and stats_sell["rise_intraday_pct"] >= cfg["intraday_rise_pct"]
    ):
        razones.append(
            f"+{stats_sell['rise_intraday_pct']:.2f}% en {cfg['intraday_hours']}h"
        )

    if stats_sell["n"] >= cfg["min_samples"]:
        if stats_sell["percentil"] >= cfg["percentil_venta"]:
            razones.append(f"P{stats_sell['percentil']:.0f} ≥ P{cfg['percentil_venta']:.0f}")
        if stats_sell["zscore"] >= cfg["zscore_venta"]:
            razones.append(f"Z {stats_sell['zscore']:+.2f} ≥ {cfg['zscore_venta']:+.2f}")

    return bool(razones), razones


def en_cooldown(ultimo_iso: Optional[str], minutos: int, now_utc: datetime) -> bool:
    if not ultimo_iso:
        return False
    try:
        ultimo = datetime.fromisoformat(ultimo_iso)
        if ultimo.tzinfo is None:
            ultimo = ultimo.replace(tzinfo=timezone.utc)
        return (now_utc - ultimo) < timedelta(minutes=minutos)
    except Exception:
        return False


def enviar_telegram(
    token: str,
    chat_id: str,
    mensaje_html: str,
    buttons: Optional[List[List[Dict[str, str]]]] = None,
) -> None:
    if not token or not chat_id:
        raise RuntimeError(
            "Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en las variables de entorno."
        )
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": mensaje_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()


def enviar_foto_telegram(
    token: str,
    chat_id: str,
    ruta_png: Path,
    caption_html: str = "",
    buttons: Optional[List[List[Dict[str, str]]]] = None,
) -> None:
    if not token or not chat_id:
        raise RuntimeError(
            "Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en las variables de entorno."
        )
    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    with ruta_png.open("rb") as foto:
        data: Dict[str, Any] = {"chat_id": chat_id, "parse_mode": "HTML"}
        if caption_html:
            data["caption"] = caption_html[:1024]
        if buttons:
            data["reply_markup"] = json.dumps({"inline_keyboard": buttons})
        resp = requests.post(url, data=data, files={"photo": foto}, timeout=30)
    resp.raise_for_status()


def _percentil_valor(valores: List[float], p: float) -> Optional[float]:
    if not valores:
        return None
    ordenados = sorted(valores)
    idx = (len(ordenados) - 1) * (p / 100.0)
    lo = int(idx)
    hi = min(lo + 1, len(ordenados) - 1)
    frac = idx - lo
    return ordenados[lo] * (1.0 - frac) + ordenados[hi] * frac


def generar_grafico_3d(
    filas: List[Dict[str, str]],
    now_utc: datetime,
    cfg: Dict[str, Any],
    salida_png: Path,
) -> Optional[Path]:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    desde = now_utc - timedelta(days=cfg["window_days"])
    tiempos: List[datetime] = []
    compras: List[float] = []
    ventas: List[float] = []

    for row in filas:
        try:
            ts = datetime.fromisoformat(row["timestamp_utc"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts < desde:
                continue
            b_raw = row.get("p2p_buy_mediana", "").strip()
            s_raw = row.get("p2p_sell_mediana", "").strip()
            if not b_raw or not s_raw:
                continue
            tiempos.append(ts.astimezone(CARACAS_TZ))
            compras.append(float(b_raw))
            ventas.append(float(s_raw))
        except Exception:
            continue

    if len(tiempos) < 2:
        return None

    BG = "#0b1120"
    PANEL = "#0f172a"
    GRID = "#1e293b"
    TEXT = "#f8fafc"
    MUTED = "#94a3b8"
    GREEN = "#10b981"
    RED = "#f43f5e"

    p_buy = _percentil_valor(compras, cfg["percentil_compra"]) if len(compras) >= cfg["min_samples"] else None
    p_sell = _percentil_valor(ventas, cfg["percentil_venta"]) if len(ventas) >= cfg["min_samples"] else None
    spread_pct = ((compras[-1] - ventas[-1]) / ventas[-1]) * 100.0 if ventas[-1] > 0 else 0.0

    ymin_vals = [min(ventas), min(compras)]
    ymax_vals = [max(compras), max(ventas)]
    if p_buy is not None:
        ymin_vals.append(p_buy)
    if p_sell is not None:
        ymax_vals.append(p_sell)
    margen = max(3.0, (max(ymax_vals) - min(ymin_vals)) * 0.12)
    ymin = min(ymin_vals) - margen
    ymax = max(ymax_vals) + margen

    fig, ax = plt.subplots(figsize=(10.5, 5.6), dpi=160)
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(PANEL)

    ax.fill_between(tiempos, ventas, compras, color="#38bdf8", alpha=0.075, zorder=1)

    if p_buy is not None:
        ax.axhspan(ymin, p_buy, color=GREEN, alpha=0.05, zorder=0)
        ax.axhline(p_buy, color=GREEN, linestyle="--", linewidth=0.95, alpha=0.6, zorder=2)
    if p_sell is not None:
        ax.axhspan(p_sell, ymax, color=RED, alpha=0.05, zorder=0)
        ax.axhline(p_sell, color=RED, linestyle="--", linewidth=0.95, alpha=0.6, zorder=2)

    ax.plot(tiempos, compras, color=GREEN, linewidth=2.2, label=f"Compra  {compras[-1]:,.2f} Bs.", zorder=3)
    ax.plot(tiempos, ventas, color=RED, linewidth=2.2, label=f"Venta     {ventas[-1]:,.2f} Bs.", zorder=3)

    ax.scatter([tiempos[-1]], [compras[-1]], color=GREEN, s=115, alpha=0.25, zorder=4)
    ax.scatter([tiempos[-1]], [compras[-1]], color=GREEN, s=38, edgecolor=TEXT, linewidth=0.8, zorder=5)
    ax.scatter([tiempos[-1]], [ventas[-1]], color=RED, s=115, alpha=0.25, zorder=4)
    ax.scatter([tiempos[-1]], [ventas[-1]], color=RED, s=38, edgecolor=TEXT, linewidth=0.8, zorder=5)

    span = tiempos[-1] - tiempos[0]
    pad_right = max(timedelta(minutes=30), span * 0.11)
    offset_pill = max(timedelta(minutes=5), span * 0.012)
    offset_label = max(timedelta(minutes=5), span * 0.018)
    ax.set_xlim(tiempos[0], tiempos[-1] + pad_right)
    ax.set_ylim(ymin, ymax)

    ax.text(
        tiempos[-1] + offset_pill, compras[-1],
        f" {compras[-1]:,.2f} ",
        color=BG, fontsize=8.5, fontweight="bold", va="center",
        bbox=dict(boxstyle="round,pad=0.28", facecolor=GREEN, edgecolor="none"),
        zorder=6,
    )
    ax.text(
        tiempos[-1] + offset_pill, ventas[-1],
        f" {ventas[-1]:,.2f} ",
        color=TEXT, fontsize=8.5, fontweight="bold", va="center",
        bbox=dict(boxstyle="round,pad=0.28", facecolor=RED, edgecolor="none"),
        zorder=6,
    )

    if p_buy is not None:
        ax.text(
            tiempos[0] + offset_label, p_buy,
            f" P{cfg['percentil_compra']:.0f} Compra  {p_buy:,.2f} ",
            color=GREEN, fontsize=7.6, fontweight="bold", va="center",
            bbox=dict(boxstyle="round,pad=0.22", facecolor=BG, edgecolor=GREEN, linewidth=0.6, alpha=0.92),
            zorder=6,
        )
    if p_sell is not None:
        ax.text(
            tiempos[0] + offset_label, p_sell,
            f" P{cfg['percentil_venta']:.0f} Venta  {p_sell:,.2f} ",
            color=RED, fontsize=7.6, fontweight="bold", va="center",
            bbox=dict(boxstyle="round,pad=0.22", facecolor=BG, edgecolor=RED, linewidth=0.6, alpha=0.92),
            zorder=6,
        )

    ax.yaxis.tick_right()
    ax.tick_params(axis="y", colors=MUTED, labelsize=8.5, length=0, pad=6)
    ax.tick_params(axis="x", colors=MUTED, labelsize=8.2, length=0, pad=8)
    ax.grid(axis="y", color=GRID, linestyle="-", linewidth=0.75, alpha=0.9)
    ax.grid(axis="x", color=GRID, linestyle=":", linewidth=0.6, alpha=0.55)
    for side in ("top", "left"):
        ax.spines[side].set_visible(False)
    for side in ("right", "bottom"):
        ax.spines[side].set_color(GRID)

    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m\n%H:%M", tz=CARACAS_TZ))

    sub_bancos = bancos_corto(cfg["pay_types"])
    fig.text(0.055, 0.935, "USDT / VES", color=TEXT, fontsize=15.5, fontweight="bold", va="center")
    fig.text(0.205, 0.935, f"BINANCE P2P  ·  {cfg['window_days']} DÍAS", color=MUTED, fontsize=9.2, fontweight="bold", va="center")
    fig.text(0.055, 0.888, f"{sub_bancos}  ·  Mediana top {cfg['top_n_ads']} comerciantes verificados", color=MUTED, fontsize=8.5, va="center")

    fig.text(
        0.945, 0.922,
        f"Spread  {spread_pct:.2f}%",
        color="#38bdf8", fontsize=9.2, fontweight="bold", ha="right", va="center",
        bbox=dict(boxstyle="round,pad=0.38", facecolor="#082f49", edgecolor="#0ea5e9", linewidth=0.9),
    )

    ax.legend(
        loc="upper left", bbox_to_anchor=(0.0, 1.09), ncol=2, frameon=False,
        labelcolor=TEXT, fontsize=8.8, handlelength=1.8, columnspacing=1.8,
    )

    fig.text(0.055, 0.025, f"{len(compras)} muestras  ·  Hora Venezuela (VET)", color="#64748b", fontsize=7.6)
    fig.text(0.945, 0.025, "bot-p2p-ves", color="#64748b", fontsize=7.6, ha="right", fontweight="bold")

    plt.subplots_adjust(left=0.055, right=0.905, top=0.79, bottom=0.145)
    salida_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(salida_png, facecolor=BG)
    plt.close(fig)
    return salida_png


def parsear_monto_opcional(texto: str) -> Optional[float]:
    partes = texto.strip().split()
    if len(partes) < 2:
        return None
    raw = partes[1].strip().replace(" ", "")
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        raw = raw.replace(",", ".")
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def etiqueta_veredicto(
    stats: Dict[str, Any], cfg: Dict[str, Any], es_compra: bool
) -> str:
    if not stats or stats.get("n", 0) < cfg["min_samples"]:
        return "⚪ SIN DATOS"
    p = stats["percentil"]
    z = stats["zscore"]
    if es_compra:
        if p <= cfg["percentil_compra"] or z <= cfg["zscore_compra"]:
            return "🟢 BUEN PRECIO"
        if p >= cfg["percentil_venta"]:
            return "🔴 COSTOSO"
        return "⚪ PROMEDIO"
    else:
        if p >= cfg["percentil_venta"] or z >= cfg["zscore_venta"]:
            return "🔴 COSTOSO"
        if p <= cfg["percentil_compra"]:
            return "🟢 BUEN PRECIO"
        return "⚪ PROMEDIO"


def etiqueta_veredicto_larga(
    stats: Dict[str, Any], cfg: Dict[str, Any], es_compra: bool
) -> str:
    if not stats or stats.get("n", 0) < cfg["min_samples"]:
        return "⚪ Sin suficientes muestras"
    p = stats["percentil"]
    z = stats["zscore"]
    if es_compra:
        if p <= cfg["percentil_compra"] or z <= cfg["zscore_compra"]:
            return "🟢 BUEN PRECIO para comprar"
        if p >= cfg["percentil_venta"]:
            return "🔴 COSTOSO para comprar"
        return "⚪ En precio promedio"
    else:
        if p >= cfg["percentil_venta"] or z >= cfg["zscore_venta"]:
            return "🔴 COSTOSO para vender (buen punto)"
        if p <= cfg["percentil_compra"]:
            return "🟢 Precio bajo para vender"
        return "⚪ En precio promedio"


def leer_comandos_telegram(
    token: str,
    chat_id_autorizado: str,
    last_update_id: Optional[int],
) -> Tuple[List[Tuple[str, Optional[float]]], Optional[int]]:
    if not token or not chat_id_autorizado:
        return [], last_update_id

    url = f"https://api.telegram.org/bot{token}/getUpdates"
    params: Dict[str, Any] = {"timeout": 0, "allowed_updates": '["message"]'}
    if last_update_id is not None:
        params["offset"] = int(last_update_id) + 1

    resp = requests.get(url, params=params, timeout=10)
    resp.raise_for_status()
    updates = resp.json().get("result") or []

    nuevo_last_id = last_update_id
    comandos: List[Tuple[str, Optional[float]]] = []
    chat_id_str = str(chat_id_autorizado).strip()

    for upd in updates:
        upd_id = upd.get("update_id")
        if upd_id is not None and (nuevo_last_id is None or int(upd_id) > int(nuevo_last_id)):
            nuevo_last_id = int(upd_id)

        msg = upd.get("message") or {}
        remitente = str((msg.get("chat") or {}).get("id", "")).strip()
        if remitente != chat_id_str:
            continue

        texto = (msg.get("text") or "").strip()
        if not texto.startswith("/"):
            continue
        cmd = texto.split()[0].split("@")[0].lower()
        if cmd in {"/precio", "/comprar", "/vender", "/tasa", "/rango", "/grafico", "/horas", "/compre", "/ayuda", "/help", "/start"}:
            normalizado = "/ayuda" if cmd in {"/help", "/start"} else cmd
            arg = parsear_monto_opcional(texto) if normalizado in {"/comprar", "/vender", "/tasa", "/compre"} else None
            par = (normalizado, arg)
            if par not in comandos:
                comandos.append(par)

    return comandos, nuevo_last_id


def linea_ganancia(precio_venta: float, mi_compra: Optional[float]) -> Optional[str]:
    if mi_compra is None or mi_compra <= 0:
        return None
    diff_bs = precio_venta - mi_compra
    diff_pct = (diff_bs / mi_compra) * 100.0
    signo = "+" if diff_bs >= 0 else ""
    return f"PnL  <code>{signo}{diff_pct:.2f}%</code> <i>({diff_bs:+,.2f} Bs. vs {mi_compra:,.2f})</i>"


def formatear_alerta_lado(
    lado: str,
    razones: List[str],
    now_vet: datetime,
    buy: Dict[str, Any],
    sell: Dict[str, Any],
    spread_pct: float,
    stats: Dict[str, Any],
    cfg: Dict[str, Any],
    estado_confirmacion: str = "CONFIRMADA",
    mi_compra: Optional[float] = None,
) -> Tuple[str, List[List[Dict[str, str]]]]:
    es_compra = lado == "BUY"
    icono = "🟢" if es_compra else "🔴"
    accion = "COMPRA" if es_compra else "VENTA"
    tag_conf = "1.ª LECTURA" if estado_confirmacion == "PRIMERA" else "CONFIRMADA (2/2)"
    datos_lado = buy if es_compra else sell
    mejor = datos_lado["mejor"]
    link_ad = BINANCE_AD_URL.format(adv_no=mejor["adv_no"])
    bancos = html.escape(bancos_corto(cfg["pay_types"]))
    nick = html.escape(mejor["nick"])

    bloque_precios = (
        f"Compra P2P  {buy['mediana']:>10,.2f} Bs.\n"
        f"Venta P2P   {sell['mediana']:>10,.2f} Bs.\n"
        f"Spread      {spread_pct:>10.2f}%"
    )

    lineas = [
        f"<b>{icono} SEÑAL DE {accion} · {tag_conf}</b>",
        f"<code>{fecha_corta_vet(now_vet)}</code>",
        f"<code>{SEP}</code>",
        f"<pre>{bloque_precios}</pre>",
    ]

    if stats["n"] > 0:
        bar = barra_percentil(stats["percentil"])
        lineas.extend(
            [
                "",
                f"<b>Posición {cfg['window_days']}D</b> <i>({stats['n']} muestras)</i>",
                f"<code>{bar}  P{stats['percentil']:.0f}  (Z {stats['zscore']:+.2f})</code>",
                f"Mín <code>{stats['min']:,.2f}</code> · Prom <code>{stats['media']:,.2f}</code> · Máx <code>{stats['max']:,.2f}</code>",
            ]
        )

    if not es_compra:
        lg = linea_ganancia(sell["mediana"], mi_compra)
        if lg:
            lineas.append(lg)

    lineas.extend(
        [
            f"<code>{SEP}</code>",
            f"<b>Mejor oferta:</b> <code>{mejor['price']:,.2f} Bs.</code>",
            f"{nick} · <code>{mejor['finish_rate']*100:.1f}%</code> · <code>{mejor['order_count']} órd.</code>",
            f"<i>{html.escape(' · '.join(razones))}</i>",
            f"<i>{bancos} · {cfg['monto_bs']:,} Bs.</i>",
        ]
    )

    buttons = [[{"text": f"↗ Abrir anuncio · {mejor['price']:,.2f} Bs.", "url": link_ad}]]
    return "\n".join(lineas), buttons


def formatear_resumen(
    titulo: str,
    now_vet: datetime,
    buy: Dict[str, Any],
    sell: Dict[str, Any],
    spread_pct: float,
    stats_buy: Dict[str, Any],
    stats_sell: Dict[str, Any],
    cfg: Dict[str, Any],
    mi_compra: Optional[float] = None,
) -> Tuple[str, List[List[Dict[str, str]]]]:
    mejor_buy = buy["mejor"]
    mejor_sell = sell["mejor"]
    link_buy = BINANCE_AD_URL.format(adv_no=mejor_buy["adv_no"])
    link_sell = BINANCE_AD_URL.format(adv_no=mejor_sell["adv_no"])
    bancos = html.escape(bancos_corto(cfg["pay_types"]))
    ver_b = etiqueta_veredicto(stats_buy, cfg, es_compra=True)
    ver_s = etiqueta_veredicto(stats_sell, cfg, es_compra=False)

    lineas = [
        f"<b>{html.escape(titulo)}</b>",
        f"<code>{fecha_corta_vet(now_vet)}</code>",
        f"<code>{SEP}</code>",
        f"<b>Compra</b>   <code>{buy['mediana']:,.2f} Bs.</code>   {ver_b}",
    ]
    if stats_buy["n"] > 0:
        lineas.append(
            f"<code>{barra_percentil(stats_buy['percentil'])}  P{stats_buy['percentil']:.0f}</code> · Prom <code>{stats_buy['media']:,.2f}</code>"
        )
    lineas.extend(
        [
            "",
            f"<b>Venta</b>    <code>{sell['mediana']:,.2f} Bs.</code>   {ver_s}",
        ]
    )
    if stats_sell["n"] > 0:
        lineas.append(
            f"<code>{barra_percentil(stats_sell['percentil'])}  P{stats_sell['percentil']:.0f}</code> · Prom <code>{stats_sell['media']:,.2f}</code>"
        )

    lineas.append("")
    pie_spread = f"Spread <code>{spread_pct:.2f}%</code>"
    lg = linea_ganancia(sell["mediana"], mi_compra)
    if lg:
        pie_spread += f" · {lg}"
    lineas.append(pie_spread)

    lineas.extend(
        [
            f"<code>{SEP}</code>",
            f"<i>{bancos} · {cfg['monto_bs']:,} Bs. · mín. {cfg['min_usdt_available']:,.0f} USDT</i>",
        ]
    )

    buttons = [
        [
            {"text": f"↗ Compra · {mejor_buy['price']:,.2f}", "url": link_buy},
            {"text": f"↗ Venta · {mejor_sell['price']:,.2f}", "url": link_sell},
        ]
    ]
    return "\n".join(lineas), buttons


def formatear_consulta_comprar(
    monto_bs: float,
    filas: List[Dict[str, str]],
    now_utc: datetime,
    now_vet: datetime,
    cfg: Dict[str, Any],
) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
    monto_int = max(1, int(round(monto_bs)))
    try:
        res = consultar_p2p(
            trade_type="BUY",
            monto_bs=monto_int,
            pay_types=cfg["pay_types"],
            publisher_type=cfg["publisher_type"],
            min_finish_rate=cfg["min_finish_rate"],
            min_month_orders=cfg["min_month_orders"],
            min_usdt_available=0.0,
            top_n_ads=cfg["top_n_ads"],
        )
    except Exception as exc:
        return (
            f"<b>⚪ SIN OFERTAS PARA {monto_bs:,.2f} Bs.</b>\n<i>{html.escape(str(exc))}</i>",
            None,
        )

    mejor = res["mejor"]
    tasa_mejor = mejor["price"]
    tasa_mediana = res["mediana"]
    usdt_mejor = monto_bs / tasa_mejor if tasa_mejor > 0 else 0.0
    usdt_mediana = monto_bs / tasa_mediana if tasa_mediana > 0 else 0.0
    stats_b = calcular_estadisticas(
        filas, "p2p_buy_mediana", tasa_mejor, cfg["window_days"], cfg["intraday_hours"], now_utc
    )
    ver = etiqueta_veredicto_larga(stats_b, cfg, es_compra=True)
    link = BINANCE_AD_URL.format(adv_no=mejor["adv_no"])
    bancos = html.escape(bancos_corto(cfg["pay_types"]))
    nick = html.escape(mejor["nick"])

    bloque = (
        f"Mejor tasa    {tasa_mejor:>10,.2f} Bs.\n"
        f"Recibes       {usdt_mejor:>10,.2f} USDT\n"
        f"Mediana top5  {tasa_mediana:>10,.2f} Bs."
    )
    lineas = [
        f"<b>🟢 COTIZACIÓN DE COMPRA</b>",
        f"<code>Presupuesto: {monto_bs:,.2f} Bs.</code>",
        f"<code>{SEP}</code>",
        f"Estado: <b>{html.escape(ver)}</b>",
        f"<pre>{bloque}</pre>",
    ]
    if stats_b["n"] > 0:
        lineas.append(
            f"<code>{barra_percentil(stats_b['percentil'])}  P{stats_b['percentil']:.0f}</code> · Prom {cfg['window_days']}D <code>{stats_b['media']:,.2f}</code>"
        )
    lineas.extend(
        [
            f"<code>{SEP}</code>",
            f"{nick} · <code>{mejor['finish_rate']*100:.1f}%</code> · <code>{mejor['available_usdt']:,.0f} USDT disp.</code>",
            f"<i>{bancos} · Mediana ≈ {usdt_mediana:,.2f} USDT · {fecha_corta_vet(now_vet)}</i>",
        ]
    )
    buttons = [[{"text": f"↗ Ir a comprar {monto_bs:,.0f} Bs.", "url": link}]]
    return "\n".join(lineas), buttons


def formatear_consulta_vender(
    cantidad_usdt: float,
    tasa_ref: float,
    filas: List[Dict[str, str]],
    now_utc: datetime,
    now_vet: datetime,
    cfg: Dict[str, Any],
    mi_compra: Optional[float] = None,
) -> Tuple[str, Optional[List[List[Dict[str, str]]]]]:
    monto_bs_est = max(1, int(round(cantidad_usdt * tasa_ref)))
    try:
        res = consultar_p2p(
            trade_type="SELL",
            monto_bs=monto_bs_est,
            pay_types=cfg["pay_types"],
            publisher_type=cfg["publisher_type"],
            min_finish_rate=cfg["min_finish_rate"],
            min_month_orders=cfg["min_month_orders"],
            min_usdt_available=cantidad_usdt * 0.9,
            top_n_ads=cfg["top_n_ads"],
        )
    except Exception as exc:
        return (
            f"<b>⚪ SIN OFERTAS PARA {cantidad_usdt:,.2f} USDT</b>\n<i>{html.escape(str(exc))}</i>",
            None,
        )

    mejor = res["mejor"]
    tasa_mejor = mejor["price"]
    tasa_mediana = res["mediana"]
    bs_mejor = cantidad_usdt * tasa_mejor
    bs_mediana = cantidad_usdt * tasa_mediana
    stats_s = calcular_estadisticas(
        filas, "p2p_sell_mediana", tasa_mejor, cfg["window_days"], cfg["intraday_hours"], now_utc
    )
    ver = etiqueta_veredicto_larga(stats_s, cfg, es_compra=False)
    link = BINANCE_AD_URL.format(adv_no=mejor["adv_no"])
    bancos = html.escape(bancos_corto(cfg["pay_types"]))
    nick = html.escape(mejor["nick"])

    bloque = (
        f"Mejor tasa    {tasa_mejor:>10,.2f} Bs.\n"
        f"Recibes       {bs_mejor:>10,.2f} Bs.\n"
        f"Mediana top5  {tasa_mediana:>10,.2f} Bs."
    )
    lineas = [
        f"<b>🔴 COTIZACIÓN DE VENTA</b>",
        f"<code>Volumen: {cantidad_usdt:,.2f} USDT</code>",
        f"<code>{SEP}</code>",
        f"Estado: <b>{html.escape(ver)}</b>",
        f"<pre>{bloque}</pre>",
    ]
    if stats_s["n"] > 0:
        lineas.append(
            f"<code>{barra_percentil(stats_s['percentil'])}  P{stats_s['percentil']:.0f}</code> · Prom {cfg['window_days']}D <code>{stats_s['media']:,.2f}</code>"
        )
    lg = linea_ganancia(tasa_mejor, mi_compra)
    if lg:
        gan_total = (tasa_mejor - mi_compra) * cantidad_usdt
        lineas.append(lg + f" · Total <code>{gan_total:+,.2f} Bs.</code>")
    lineas.extend(
        [
            f"<code>{SEP}</code>",
            f"{nick} · <code>{mejor['finish_rate']*100:.1f}%</code> · <code>{mejor['available_usdt']:,.0f} USDT disp.</code>",
            f"<i>{bancos} · Mediana ≈ {bs_mediana:,.2f} Bs. · {fecha_corta_vet(now_vet)}</i>",
        ]
    )
    buttons = [[{"text": f"↗ Ir a vender {cantidad_usdt:,.2f} USDT", "url": link}]]
    return "\n".join(lineas), buttons


def formatear_evaluacion_precio(
    precio_eval: float,
    filas: List[Dict[str, str]],
    now_utc: datetime,
    now_vet: datetime,
    buy_actual: float,
    sell_actual: float,
    cfg: Dict[str, Any],
) -> str:
    stats_b = calcular_estadisticas(
        filas, "p2p_buy_mediana", precio_eval, cfg["window_days"], cfg["intraday_hours"], now_utc
    )
    stats_s = calcular_estadisticas(
        filas, "p2p_sell_mediana", precio_eval, cfg["window_days"], cfg["intraday_hours"], now_utc
    )
    ver_b = etiqueta_veredicto_larga(stats_b, cfg, es_compra=True)
    ver_s = etiqueta_veredicto_larga(stats_s, cfg, es_compra=False)
    diff_buy_pct = ((precio_eval - buy_actual) / buy_actual) * 100.0 if buy_actual > 0 else 0.0
    diff_sell_pct = ((precio_eval - sell_actual) / sell_actual) * 100.0 if sell_actual > 0 else 0.0

    lineas = [
        f"<b>EVALUACIÓN DE TASA · {precio_eval:,.2f} Bs.</b>",
        f"<code>{fecha_corta_vet(now_vet)}</code>",
        f"<code>{SEP}</code>",
        f"<b>Comprar:</b> {html.escape(ver_b)}",
    ]
    if stats_b["n"] > 0:
        lineas.append(
            f"<code>{barra_percentil(stats_b['percentil'])}  P{stats_b['percentil']:.0f}</code> · vs actual <code>{diff_buy_pct:+.2f}%</code>"
        )
    lineas.extend(["", f"<b>Vender:</b> {html.escape(ver_s)}"])
    if stats_s["n"] > 0:
        lineas.append(
            f"<code>{barra_percentil(stats_s['percentil'])}  P{stats_s['percentil']:.0f}</code> · vs actual <code>{diff_sell_pct:+.2f}%</code>"
        )
    lineas.extend(
        [
            f"<code>{SEP}</code>",
            f"<i>En vivo: Compra {buy_actual:,.2f} · Venta {sell_actual:,.2f} Bs.</i>",
        ]
    )
    return "\n".join(lineas)


def formatear_rangos(
    filas: List[Dict[str, str]],
    now_utc: datetime,
    now_vet: datetime,
    buy_actual: float,
    sell_actual: float,
) -> str:
    lineas = [
        "<b>RANGOS HISTÓRICOS · USDT/VES</b>",
        f"<code>{fecha_corta_vet(now_vet)}</code>",
        f"<code>{SEP}</code>",
        f"Actual: Compra <code>{buy_actual:,.2f}</code> · Venta <code>{sell_actual:,.2f}</code> Bs.",
    ]

    for etiqueta, delta in [("24 HORAS", timedelta(hours=24)), ("3 DÍAS", timedelta(days=3)), ("7 DÍAS", timedelta(days=7))]:
        desde = now_utc - delta
        b = extraer_serie(filas, "p2p_buy_mediana", desde)
        s = extraer_serie(filas, "p2p_sell_mediana", desde)
        if not b:
            lineas.append(f"\n<b>{etiqueta}</b>  <i>sin datos</i>")
            continue
        tabla = (
            f"Compra  {min(b):>8,.2f} | {statistics.mean(b):>8,.2f} | {max(b):>8,.2f}\n"
            f"Venta   {min(s):>8,.2f} | {statistics.mean(s):>8,.2f} | {max(s):>8,.2f}"
        )
        lineas.extend(
            [
                "",
                f"<b>{etiqueta}</b> <i>({len(b)} muestras · mín | prom | máx)</i>",
                f"<pre>{tabla}</pre>",
            ]
        )

    return "\n".join(lineas)


def formatear_mejores_horas(
    filas: List[Dict[str, str]],
    now_vet: datetime,
    cfg: Dict[str, Any],
) -> str:
    por_hora_buy: Dict[int, List[float]] = {}
    por_hora_sell: Dict[int, List[float]] = {}

    for row in filas:
        try:
            ts = datetime.fromisoformat(row["timestamp_utc"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            h = ts.astimezone(CARACAS_TZ).hour
            b_raw = row.get("p2p_buy_mediana", "").strip()
            s_raw = row.get("p2p_sell_mediana", "").strip()
            if b_raw:
                por_hora_buy.setdefault(h, []).append(float(b_raw))
            if s_raw:
                por_hora_sell.setdefault(h, []).append(float(s_raw))
        except Exception:
            continue

    horas_buy = sorted(
        ((h, statistics.mean(vals), len(vals)) for h, vals in por_hora_buy.items()),
        key=lambda x: x[1],
    )
    horas_sell = sorted(
        ((h, statistics.mean(vals), len(vals)) for h, vals in por_hora_sell.items()),
        key=lambda x: x[1],
        reverse=True,
    )

    lineas = [
        "<b>MEJORES HORAS · PAGO MÓVIL / BDV</b>",
        f"<code>{fecha_corta_vet(now_vet)} · {len(filas)} muestras</code>",
        f"<code>{SEP}</code>",
    ]
    if len(filas) < 96:
        lineas.append("<i>Histórico aún en formación (&lt; 24h); gana precisión tras 1–2 semanas.</i>\n")

    lineas.append("<b>🟢 Mejores horas para comprar</b>")
    for h, prom, n in horas_buy[:3]:
        lineas.append(f"<code>{h:02d}:00–{h:02d}:59</code>  <code>{prom:,.2f} Bs.</code>  <i>({n})</i>")
    if not horas_buy:
        lineas.append("<i>Sin datos</i>")

    lineas.extend(["", "<b>🔴 Mejores horas para vender</b>"])
    for h, prom, n in horas_sell[:3]:
        lineas.append(f"<code>{h:02d}:00–{h:02d}:59</code>  <code>{prom:,.2f} Bs.</code>  <i>({n})</i>")
    if not horas_sell:
        lineas.append("<i>Sin datos</i>")

    return "\n".join(lineas)


def formatear_ayuda(cfg: Dict[str, Any]) -> str:
    bancos = html.escape(bancos_corto(cfg["pay_types"]))
    horario = f"{cfg['alert_start_vet'].strftime('%H:%M')}–{cfg['alert_end_vet'].strftime('%H:%M')} VET"
    return "\n".join(
        [
            "<b>COMANDOS · BOT P2P VES</b>",
            f"<code>{SEP}</code>",
            "<code>/precio</code>          Mercado en vivo y veredicto",
            "<code>/comprar 162300</code>  Evalúa compra en Bs.",
            "<code>/vender 150</code>      Evalúa venta en USDT",
            "<code>/tasa 1120</code>       Evalúa una tasa por 1 USDT",
            "<code>/rango</code>           Rangos de 24h, 3d y 7d",
            "<code>/grafico</code>         Gráfico PNG últimos 3 días",
            "<code>/horas</code>           Mejores horas (VET)",
            "<code>/compre 1120</code>     Guarda tu precio de compra",
            f"<code>{SEP}</code>",
            f"<i>{bancos} · {cfg['monto_bs']:,} Bs. · mín. {cfg['min_usdt_available']:,.0f} USDT</i>",
            f"<i>Alertas: {horario} · Spread ≤ {cfg['max_spread_pct']:.1f}%</i>",
        ]
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Monitor Binance P2P USDT/VES con diseño fintech y comandos Telegram."
    )
    parser.add_argument("--list-pay-types", action="store_true")
    parser.add_argument("--force-report", action="store_true")
    args = parser.parse_args()

    cfg = cargar_config()

    if args.list_pay_types:
        listar_pay_types(cfg["monto_bs"])
        return 0

    now_utc = datetime.now(timezone.utc)
    now_vet = now_utc.astimezone(CARACAS_TZ)

    buy = consultar_p2p(
        trade_type="BUY",
        monto_bs=cfg["monto_bs"],
        pay_types=cfg["pay_types"],
        publisher_type=cfg["publisher_type"],
        min_finish_rate=cfg["min_finish_rate"],
        min_month_orders=cfg["min_month_orders"],
        min_usdt_available=cfg["min_usdt_available"],
        top_n_ads=cfg["top_n_ads"],
    )
    sell = consultar_p2p(
        trade_type="SELL",
        monto_bs=cfg["monto_bs"],
        pay_types=cfg["pay_types"],
        publisher_type=cfg["publisher_type"],
        min_finish_rate=cfg["min_finish_rate"],
        min_month_orders=cfg["min_month_orders"],
        min_usdt_available=cfg["min_usdt_available"],
        top_n_ads=cfg["top_n_ads"],
    )

    spread_pct = (
        round(((buy["mediana"] - sell["mediana"]) / sell["mediana"]) * 100.0, 2)
        if sell["mediana"] > 0
        else 0.0
    )

    filas = leer_historico(cfg["retention_days"])
    stats_buy = calcular_estadisticas(
        filas, "p2p_buy_mediana", buy["mediana"], cfg["window_days"], cfg["intraday_hours"], now_utc
    )
    stats_sell = calcular_estadisticas(
        filas, "p2p_sell_mediana", sell["mediana"], cfg["window_days"], cfg["intraday_hours"], now_utc
    )

    nueva_fila = {
        "timestamp_utc": now_utc.isoformat(),
        "timestamp_vet": now_vet.strftime("%Y-%m-%d %H:%M:%S"),
        "p2p_buy_mediana": buy["mediana"],
        "p2p_sell_mediana": sell["mediana"],
        "spread_p2p_pct": spread_pct,
        "monto_bs": cfg["monto_bs"],
        "pay_types": "|".join(cfg["pay_types"]),
        "n_ads_buy": buy["n_ads"],
        "n_ads_sell": sell["n_ads"],
        "mejor_compra_anunciante": buy["mejor"]["nick"],
        "mejor_compra_adv_no": buy["mejor"]["adv_no"],
        "mejor_venta_anunciante": sell["mejor"]["nick"],
        "mejor_venta_adv_no": sell["mejor"]["adv_no"],
    }
    guardar_historico(filas, nueva_fila)

    estado = cargar_estado()

    comandos_pendientes: List[Tuple[str, Optional[float]]] = []
    if not cfg["dry_run"] and cfg["telegram_token"] and cfg["telegram_chat_id"]:
        try:
            comandos_pendientes, nuevo_update_id = leer_comandos_telegram(
                cfg["telegram_token"],
                cfg["telegram_chat_id"],
                estado.get("last_telegram_update_id"),
            )
            if nuevo_update_id is not None:
                estado["last_telegram_update_id"] = nuevo_update_id
        except Exception as exc:
            print(f"AVISO: no se pudieron leer comandos de Telegram: {exc}")

    mi_compra_activa = estado.get("mi_precio_compra")
    if mi_compra_activa is None:
        mi_compra_activa = cfg["mi_precio_compra"]
    else:
        mi_compra_activa = float(mi_compra_activa)

    spread_sano = spread_pct <= cfg["max_spread_pct"]
    horario_ok = en_horario_alertas(now_vet, cfg["alert_start_vet"], cfg["alert_end_vet"])

    es_compra_barata, razones_buy = evaluar_compra_barata(buy["mediana"], stats_buy, cfg)
    es_venta_cara, razones_sell = evaluar_venta_cara(sell["mediana"], stats_sell, cfg)

    hits_buy = int(estado.get("consecutive_buy_hits", 0)) + 1 if (es_compra_barata and spread_sano) else 0
    hits_sell = int(estado.get("consecutive_sell_hits", 0)) + 1 if (es_venta_cara and spread_sano) else 0
    estado["consecutive_buy_hits"] = hits_buy
    estado["consecutive_sell_hits"] = hits_sell

    en_cd_buy = en_cooldown(estado.get("last_buy_alert_utc"), cfg["cooldown_minutes"], now_utc)
    en_cd_sell = en_cooldown(estado.get("last_sell_alert_utc"), cfg["cooldown_minutes"], now_utc)

    enviar_buy_1 = horario_ok and spread_sano and hits_buy == 1 and not en_cd_buy
    enviar_buy_conf = horario_ok and spread_sano and hits_buy >= 2 and not en_cd_buy

    enviar_sell_1 = horario_ok and spread_sano and hits_sell == 1 and not en_cd_sell
    enviar_sell_conf = horario_ok and spread_sano and hits_sell >= 2 and not en_cd_sell

    debe_enviar_heartbeat = (
        horario_ok
        and cfg["heartbeat_hours"] > 0
        and not en_cooldown(estado.get("last_heartbeat_utc"), cfg["heartbeat_hours"] * 60, now_utc)
    )

    print(
        f"[{now_vet.strftime('%Y-%m-%d %H:%M VET')}] "
        f"P2P_BUY={buy['mediana']:.2f} | P2P_SELL={sell['mediana']:.2f} | "
        f"Spread={spread_pct:.2f}% (sano={spread_sano}) | HorarioOK={horario_ok} | "
        f"Muestras({cfg['window_days']}d)={stats_buy['n']} | "
        f"CompraBarata={es_compra_barata}(racha={hits_buy}) | "
        f"VentaCara={es_venta_cara}(racha={hits_sell}) | "
        f"Comandos={comandos_pendientes}"
    )

    mensajes_enviados: List[str] = []
    grafico_path = Path("/tmp/grafico_3d.png")

    def enviar_grafico_si_hay(caption: str) -> None:
        try:
            png = generar_grafico_3d(filas, now_utc, cfg, grafico_path)
            if png and not cfg["dry_run"]:
                enviar_foto_telegram(
                    cfg["telegram_token"], cfg["telegram_chat_id"], png, caption
                )
        except Exception as exc:
            print(f"AVISO: no se pudo generar/enviar el gráfico: {exc}")

    if enviar_buy_1 or enviar_buy_conf:
        etq = "CONFIRMADA" if enviar_buy_conf else "PRIMERA"
        msg_buy, btns_buy = formatear_alerta_lado(
            "BUY", razones_buy, now_vet, buy, sell, spread_pct, stats_buy, cfg, etq
        )
        mensajes_enviados.append(msg_buy)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_buy, btns_buy)
            if enviar_buy_conf:
                estado["last_buy_alert_utc"] = now_utc.isoformat()
                estado["last_heartbeat_utc"] = now_utc.isoformat()

    if enviar_sell_1 or enviar_sell_conf:
        etq = "CONFIRMADA" if enviar_sell_conf else "PRIMERA"
        msg_sell, btns_sell = formatear_alerta_lado(
            "SELL", razones_sell, now_vet, buy, sell, spread_pct, stats_sell, cfg, etq, mi_compra_activa
        )
        mensajes_enviados.append(msg_sell)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_sell, btns_sell)
            if enviar_sell_conf:
                estado["last_sell_alert_utc"] = now_utc.isoformat()
                estado["last_heartbeat_utc"] = now_utc.isoformat()

    ya_envio_precio = False
    for cmd, arg_precio in comandos_pendientes:
        btns_cmd: Optional[List[List[Dict[str, str]]]] = None
        if cmd == "/grafico":
            cap = (
                f"<b>USDT/VES · {cfg['window_days']}D</b> · "
                f"Compra <code>{buy['mediana']:,.2f}</code> · Venta <code>{sell['mediana']:,.2f}</code> Bs."
            )
            enviar_grafico_si_hay(cap)
            mensajes_enviados.append("[grafico_3d.png]")
            continue
        elif cmd == "/comprar":
            if arg_precio is not None:
                msg_cmd, btns_cmd = formatear_consulta_comprar(arg_precio, filas, now_utc, now_vet, cfg)
            else:
                msg_cmd = "Indica tu monto en Bs. Ejemplo: <code>/comprar 162300</code>"
        elif cmd == "/vender":
            if arg_precio is not None:
                msg_cmd, btns_cmd = formatear_consulta_vender(
                    arg_precio, sell["mediana"], filas, now_utc, now_vet, cfg, mi_compra_activa
                )
            else:
                msg_cmd = "Indica cuántos USDT quieres vender. Ejemplo: <code>/vender 150</code>"
        elif cmd == "/tasa":
            if arg_precio is not None:
                msg_cmd = formatear_evaluacion_precio(
                    arg_precio, filas, now_utc, now_vet, buy["mediana"], sell["mediana"], cfg
                )
            else:
                msg_cmd = "Indica la tasa por 1 USDT. Ejemplo: <code>/tasa 1120</code>"
        elif cmd == "/precio":
            msg_cmd, btns_cmd = formatear_resumen(
                "USDT/VES · BINANCE P2P", now_vet, buy, sell, spread_pct, stats_buy, stats_sell, cfg, mi_compra_activa
            )
            ya_envio_precio = True
        elif cmd == "/rango":
            msg_cmd = formatear_rangos(filas, now_utc, now_vet, buy["mediana"], sell["mediana"])
        elif cmd == "/horas":
            msg_cmd = formatear_mejores_horas(filas, now_vet, cfg)
        elif cmd == "/compre":
            if arg_precio is not None:
                estado["mi_precio_compra"] = round(arg_precio, 4)
                mi_compra_activa = round(arg_precio, 4)
                lg = linea_ganancia(sell["mediana"], mi_compra_activa) or ""
                msg_cmd = (
                    f"<b>COMPRA GUARDADA · {mi_compra_activa:,.2f} Bs.</b>\n"
                    f"Venta actual <code>{sell['mediana']:,.2f} Bs.</code>\n{lg}"
                )
            elif mi_compra_activa is not None:
                lg = linea_ganancia(sell["mediana"], mi_compra_activa) or ""
                msg_cmd = (
                    f"<b>TU PRECIO DE COMPRA · {mi_compra_activa:,.2f} Bs.</b>\n{lg}\n"
                    f"<i>Cambiar:</i> <code>/compre 1120</code>"
                )
            else:
                msg_cmd = "No tienes precio guardado. Ejemplo: <code>/compre 1120</code>"
        else:
            msg_cmd = formatear_ayuda(cfg)

        mensajes_enviados.append(msg_cmd)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_cmd, btns_cmd)

    if not ya_envio_precio and not mensajes_enviados and (args.force_report or debe_enviar_heartbeat):
        titulo = (
            "USDT/VES · REPORTE EN VIVO"
            if args.force_report
            else "USDT/VES · RESUMEN DIARIO"
        )
        msg_res, btns_res = formatear_resumen(
            titulo, now_vet, buy, sell, spread_pct, stats_buy, stats_sell, cfg, mi_compra_activa
        )
        mensajes_enviados.append(msg_res)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_res, btns_res)
            cap = (
                f"<b>USDT/VES · {cfg['window_days']}D</b> · "
                f"Compra <code>{buy['mediana']:,.2f}</code> · Venta <code>{sell['mediana']:,.2f}</code> Bs."
            )
            enviar_grafico_si_hay(cap)
            estado["last_heartbeat_utc"] = now_utc.isoformat()

    if mensajes_enviados and cfg["dry_run"]:
        for m in mensajes_enviados:
            print("\n--- DRY RUN ---")
            print(m)

    guardar_estado(estado)
    return 0


if __name__ == "__main__":
    sys.exit(main())
