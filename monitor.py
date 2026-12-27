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
        # Reglas estadísticas y fijas de COMPRA (USDT barato)
        "percentil_compra": env_float("PERCENTIL_COMPRA", 15.0) or 15.0,
        "zscore_compra": env_float("ZSCORE_COMPRA", -1.5) or -1.5,
        "precio_compra_objetivo": env_float("PRECIO_COMPRA_OBJETIVO", None),
        # Reglas estadísticas y fijas de VENTA (USDT caro)
        "percentil_venta": env_float("PERCENTIL_VENTA", 85.0) or 85.0,
        "zscore_venta": env_float("ZSCORE_VENTA", 1.5) or 1.5,
        "precio_venta_objetivo": env_float("PRECIO_VENTA_OBJETIVO", None),
        # Detector intradiario (caída/subida rápida en N horas)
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
    """Imprime los códigos exactos de métodos de pago vistos en anuncios VES."""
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
        razones.append(f"Precio ≤ objetivo fijo ({objetivo:,.2f} Bs.)")

    if (
        stats_buy["drop_intraday_pct"] is not None
        and stats_buy["drop_intraday_pct"] >= cfg["intraday_drop_pct"]
    ):
        razones.append(
            f"Caída rápida -{stats_buy['drop_intraday_pct']:.2f}% en {cfg['intraday_hours']}h "
            f"(máx {stats_buy['max_intraday']:,.2f} Bs.)"
        )

    if stats_buy["n"] >= cfg["min_samples"]:
        if stats_buy["percentil"] <= cfg["percentil_compra"]:
            razones.append(
                f"Percentil {stats_buy['percentil']:.1f}% ≤ {cfg['percentil_compra']:.0f}% "
                f"(ventana {cfg['window_days']}d)"
            )
        if stats_buy["zscore"] <= cfg["zscore_compra"]:
            razones.append(
                f"Z-score {stats_buy['zscore']:.2f} ≤ {cfg['zscore_compra']:.2f} "
                f"(prom. {stats_buy['media']:,.2f} Bs.)"
            )

    return bool(razones), razones


def evaluar_venta_cara(
    precio_sell: float, stats_sell: Dict[str, Any], cfg: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    razones: List[str] = []

    objetivo = cfg["precio_venta_objetivo"]
    if objetivo is not None and precio_sell >= objetivo:
        razones.append(f"Precio ≥ objetivo fijo ({objetivo:,.2f} Bs.)")

    if (
        stats_sell["rise_intraday_pct"] is not None
        and stats_sell["rise_intraday_pct"] >= cfg["intraday_rise_pct"]
    ):
        razones.append(
            f"Subida rápida +{stats_sell['rise_intraday_pct']:.2f}% en {cfg['intraday_hours']}h "
            f"(mín {stats_sell['min_intraday']:,.2f} Bs.)"
        )

    if stats_sell["n"] >= cfg["min_samples"]:
        if stats_sell["percentil"] >= cfg["percentil_venta"]:
            razones.append(
                f"Percentil {stats_sell['percentil']:.1f}% ≥ {cfg['percentil_venta']:.0f}% "
                f"(ventana {cfg['window_days']}d)"
            )
        if stats_sell["zscore"] >= cfg["zscore_venta"]:
            razones.append(
                f"Z-score {stats_sell['zscore']:+.2f} ≥ {cfg['zscore_venta']:+.2f} "
                f"(prom. {stats_sell['media']:,.2f} Bs.)"
            )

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


def enviar_telegram(token: str, chat_id: str, mensaje_html: str) -> None:
    if not token or not chat_id:
        raise RuntimeError(
            "Faltan TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID en las variables de entorno."
        )
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": mensaje_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()



def enviar_foto_telegram(
    token: str, chat_id: str, ruta_png: Path, caption_html: str = ""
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

    fig, ax = plt.subplots(figsize=(10, 5.2), dpi=140)
    fig.patch.set_facecolor("#0f172a")
    ax.set_facecolor("#111827")

    ax.plot(tiempos, compras, color="#22c55e", linewidth=2.1, label=f"Compra USDT ({compras[-1]:,.2f} Bs.)")
    ax.plot(tiempos, ventas, color="#ef4444", linewidth=2.1, label=f"Venta USDT ({ventas[-1]:,.2f} Bs.)")
    ax.scatter([tiempos[-1]], [compras[-1]], color="#4ade80", s=38, zorder=5)
    ax.scatter([tiempos[-1]], [ventas[-1]], color="#f87171", s=38, zorder=5)

    if len(compras) >= cfg["min_samples"]:
        p_buy = _percentil_valor(compras, cfg["percentil_compra"])
        p_sell = _percentil_valor(ventas, cfg["percentil_venta"])
        if p_buy is not None:
            ax.axhline(
                p_buy, color="#22c55e", linestyle="--", linewidth=1.0, alpha=0.65,
                label=f"Zona barata P{cfg['percentil_compra']:.0f} ({p_buy:,.2f} Bs.)",
            )
        if p_sell is not None:
            ax.axhline(
                p_sell, color="#ef4444", linestyle="--", linewidth=1.0, alpha=0.65,
                label=f"Zona cara P{cfg['percentil_venta']:.0f} ({p_sell:,.2f} Bs.)",
            )

    bancos = ", ".join(cfg["pay_types"]) if cfg["pay_types"] else "Todos"
    ax.set_title(
        f"USDT/VES Binance P2P — Últimos {cfg['window_days']} días ({bancos})",
        color="#f8fafc", fontsize=12.5, fontweight="bold", pad=12,
    )
    ax.set_ylabel("Bolívares (Bs.)", color="#cbd5e1", fontsize=10)
    ax.tick_params(colors="#cbd5e1", labelsize=8.5)
    ax.grid(color="#334155", linestyle=":", linewidth=0.7, alpha=0.8)
    for spine in ax.spines.values():
        spine.set_color("#334155")

    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d/%m %H:%M", tz=CARACAS_TZ))
    fig.autofmt_xdate(rotation=25)
    ax.legend(
        loc="upper left", frameon=True, facecolor="#1e293b", edgecolor="#334155",
        labelcolor="#e2e8f0", fontsize=8.5,
    )

    salida_png.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout()
    fig.savefig(salida_png, facecolor=fig.get_facecolor())
    plt.close(fig)
    return salida_png

def parsear_monto_opcional(texto: str) -> Optional[float]:
    partes = texto.strip().split()
    if len(partes) < 2:
        return None
    raw = partes[1].strip().replace(" ", "")
    # Acepta "1120", "1120.50", "1120,50", "1.120,50" o "1,120.50"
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
        return "⚪ Sin suficientes muestras todavía"
    p = stats["percentil"]
    z = stats["zscore"]
    if es_compra:
        if p <= cfg["percentil_compra"] or z <= cfg["zscore_compra"]:
            return "🟢 BARATO para comprar"
        if p >= cfg["percentil_venta"]:
            return "🔴 CARO para comprar"
        return "⚪ En rango normal"
    else:
        if p >= cfg["percentil_venta"] or z >= cfg["zscore_venta"]:
            return "🔴 CARO para vender (buen punto)"
        if p <= cfg["percentil_compra"]:
            return "🟢 BARATO para vender (bajo)"
        return "⚪ En rango normal"


def leer_comandos_telegram(
    token: str,
    chat_id_autorizado: str,
    last_update_id: Optional[int],
) -> Tuple[List[Tuple[str, Optional[float]]], Optional[int]]:
    """Revisa comandos pendientes (/precio [monto], /rango, /ayuda) via getUpdates."""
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
) -> str:
    es_compra = lado == "BUY"
    if estado_confirmacion == "PRIMERA":
        prefijo = "⚡ 1.ª lectura (posible)"
    else:
        prefijo = "✅ CONFIRMADA (2/2 seguidas)"
    titulo = (
        f"{prefijo} · 🟢 USDT BARATO para COMPRAR"
        if es_compra
        else f"{prefijo} · 🔴 USDT CARO para VENDER"
    )
    datos_lado = buy if es_compra else sell
    mejor = datos_lado["mejor"]
    link_ad = BINANCE_AD_URL.format(adv_no=mejor["adv_no"])
    bancos_txt = ", ".join(cfg["pay_types"]) if cfg["pay_types"] else "Todos"
    nick_esc = html.escape(mejor["nick"])
    metodos_ad = html.escape(", ".join(mejor["pay_methods"][:4]) or bancos_txt)

    lineas = [
        f"<b>{html.escape(titulo)}</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET",
        "",
        f"🟢 <b>Compra USDT (mediana top {cfg['top_n_ads']}):</b> {buy['mediana']:,.2f} Bs.",
        f"🔴 <b>Venta USDT (mediana top {cfg['top_n_ads']}):</b> {sell['mediana']:,.2f} Bs.",
        f"↔️ <b>Spread compra/venta:</b> {spread_pct:.2f}%",
    ]

    if stats["n"] > 0:
        etiqueta = "compra" if es_compra else "venta"
        lineas.extend(
            [
                "",
                f"📈 <b>Rango de {etiqueta} últimos {cfg['window_days']}d</b> ({stats['n']} muestras):",
                f"   • Mín: {stats['min']:,.2f} Bs. | Prom: {stats['media']:,.2f} Bs. | Máx: {stats['max']:,.2f} Bs.",
                f"   • Percentil actual: {stats['percentil']:.1f}% | Z-score: {stats['zscore']:+.2f}",
            ]
        )

    if not es_compra:
        lg = linea_ganancia(sell["mediana"], mi_compra)
        if lg:
            lineas.append(lg)

    lineas.append("")
    lineas.append("✅ <b>Motivo:</b> " + " · ".join(html.escape(r) for r in razones))

    accion_txt = "comprar" if es_compra else "vender"
    lineas.extend(
        [
            "",
            f"🔎 <b>Mejor anuncio para {accion_txt}:</b> {mejor['price']:,.2f} Bs.",
            f"   • Comerciante: {nick_esc} ({mejor['finish_rate']*100:.1f}% / {mejor['order_count']} órd.)",
            f"   • Filtros: {cfg['monto_bs']:,} Bs. | {html.escape(bancos_txt)}",
            f"   • Métodos: {metodos_ad}",
            f"🔗 <a href=\"{link_ad}\">Abrir anuncio en Binance P2P</a>",
        ]
    )

    return "\n".join(lineas)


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
) -> str:
    mejor_buy = buy["mejor"]
    mejor_sell = sell["mejor"]
    link_buy = BINANCE_AD_URL.format(adv_no=mejor_buy["adv_no"])
    link_sell = BINANCE_AD_URL.format(adv_no=mejor_sell["adv_no"])
    bancos_txt = ", ".join(cfg["pay_types"]) if cfg["pay_types"] else "Todos"
    horario_txt = (
        f"{cfg['alert_start_vet'].strftime('%H:%M')}–"
        f"{cfg['alert_end_vet'].strftime('%H:%M')} VET"
    )

    lineas = [
        f"<b>{html.escape(titulo)}</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET",
        "",
        f"🟢 <b>Compra USDT (mediana top {cfg['top_n_ads']}):</b> {buy['mediana']:,.2f} Bs.",
        f"🔴 <b>Venta USDT (mediana top {cfg['top_n_ads']}):</b> {sell['mediana']:,.2f} Bs.",
        f"↔️ <b>Spread compra/venta:</b> {spread_pct:.2f}% (máx sano: {cfg['max_spread_pct']:.1f}%)",
        f"🏦 <b>Filtros:</b> {cfg['monto_bs']:,} Bs. | mín. {cfg['min_usdt_available']:,.0f} USDT | {html.escape(bancos_txt)}",
        f"⏰ <b>Horario alertas:</b> {horario_txt} | Ventana: {cfg['window_days']}d | Intradiario: ±{cfg['intraday_drop_pct']:.1f}%/{cfg['intraday_hours']}h",
    ]

    lg_res = linea_ganancia(sell["mediana"], mi_compra)
    if lg_res:
        lineas.append(lg_res)

    ver_buy = etiqueta_veredicto(stats_buy, cfg, es_compra=True)
    ver_sell = etiqueta_veredicto(stats_sell, cfg, es_compra=False)
    lineas.extend(
        [
            "",
            f"📌 <b>Veredicto ({cfg['window_days']}d):</b>",
            f"   • Compra: <b>{html.escape(ver_buy)}</b>",
            f"   • Venta: <b>{html.escape(ver_sell)}</b>",
        ]
    )

    if stats_buy["n"] > 0:
        lineas.extend(
            [
                "",
                f"📊 <b>Referencia últimos {cfg['window_days']}d</b> ({stats_buy['n']} muestras):",
                f"   • <b>Compra:</b> {stats_buy['min']:,.2f} – {stats_buy['max']:,.2f} Bs. (prom. {stats_buy['media']:,.2f} | P{stats_buy['percentil']:.0f})",
                f"   • <b>Venta:</b> {stats_sell['min']:,.2f} – {stats_sell['max']:,.2f} Bs. (prom. {stats_sell['media']:,.2f} | P{stats_sell['percentil']:.0f})",
            ]
        )

    lineas.extend(
        [
            "",
            f"🟢 <a href=\"{link_buy}\">Mejor compra ({mejor_buy['price']:,.2f} Bs. · {html.escape(mejor_buy['nick'])})</a>",
            f"🔴 <a href=\"{link_sell}\">Mejor venta ({mejor_sell['price']:,.2f} Bs. · {html.escape(mejor_sell['nick'])})</a>",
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
        "<b>📊 Rangos históricos USDT/VES</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET",
        f"Actual: Compra <b>{buy_actual:,.2f}</b> | Venta <b>{sell_actual:,.2f}</b> Bs.",
    ]

    for etiqueta, delta in [("24 horas", timedelta(hours=24)), ("3 días", timedelta(days=3)), ("7 días", timedelta(days=7))]:
        desde = now_utc - delta
        b = extraer_serie(filas, "p2p_buy_mediana", desde)
        s = extraer_serie(filas, "p2p_sell_mediana", desde)
        if not b:
            lineas.append(f"\n• <b>{etiqueta}:</b> sin datos suficientes")
            continue
        lineas.extend(
            [
                "",
                f"<b>• Últimos/as {etiqueta}</b> ({len(b)} muestras):",
                f"   Compra: mín {min(b):,.2f} | prom {statistics.mean(b):,.2f} | máx {max(b):,.2f}",
                f"   Venta:  mín {min(s):,.2f} | prom {statistics.mean(s):,.2f} | máx {max(s):,.2f}",
            ]
        )

    return "\n".join(lineas)




def formatear_consulta_comprar(
    monto_bs: float,
    filas: List[Dict[str, str]],
    now_utc: datetime,
    now_vet: datetime,
    cfg: Dict[str, Any],
) -> str:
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
            f"⚠️ No encontré anuncios verificados para comprar <b>{monto_bs:,.2f} Bs.</b> "
            f"con tus filtros actuales.\n<i>Detalle:</i> {html.escape(str(exc))}"
        )

    mejor = res["mejor"]
    tasa_mejor = mejor["price"]
    tasa_mediana = res["mediana"]
    usdt_mejor = monto_bs / tasa_mejor if tasa_mejor > 0 else 0.0
    usdt_mediana = monto_bs / tasa_mediana if tasa_mediana > 0 else 0.0
    stats_b = calcular_estadisticas(
        filas, "p2p_buy_mediana", tasa_mejor, cfg["window_days"], cfg["intraday_hours"], now_utc
    )
    ver = etiqueta_veredicto(stats_b, cfg, es_compra=True)
    link = BINANCE_AD_URL.format(adv_no=mejor["adv_no"])
    bancos = ", ".join(cfg["pay_types"]) if cfg["pay_types"] else "Todos"

    lineas = [
        f"<b>🟢 Comprar con {monto_bs:,.2f} Bs.</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET · {html.escape(bancos)}",
        "",
        f"📌 <b>Veredicto ({cfg['window_days']}d): {html.escape(ver)}</b>",
        f"💵 <b>Mejor tasa para tu monto:</b> {tasa_mejor:,.2f} Bs./USDT",
        f"🪙 <b>Recibirías aprox.:</b> <b>{usdt_mejor:,.2f} USDT</b>",
        f"📊 Mediana top {cfg['top_n_ads']}: {tasa_mediana:,.2f} Bs. ({usdt_mediana:,.2f} USDT)",
    ]
    if stats_b["n"] > 0:
        lineas.append(
            f"📈 Rango {cfg['window_days']}d: {stats_b['min']:,.2f}–{stats_b['max']:,.2f} Bs. (prom. {stats_b['media']:,.2f} | P{stats_b['percentil']:.0f})"
        )
    lineas.extend(
        [
            "",
            f"🔎 {html.escape(mejor['nick'])} ({mejor['finish_rate']*100:.1f}% / {mejor['order_count']} órd. · disp. {mejor['available_usdt']:,.1f} USDT)",
            f"🔗 <a href=\"{link}\">Abrir anuncio en Binance P2P</a>",
        ]
    )
    return "\n".join(lineas)


def formatear_consulta_vender(
    cantidad_usdt: float,
    tasa_ref: float,
    filas: List[Dict[str, str]],
    now_utc: datetime,
    now_vet: datetime,
    cfg: Dict[str, Any],
    mi_compra: Optional[float] = None,
) -> str:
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
            f"⚠️ No encontré anuncios verificados para vender <b>{cantidad_usdt:,.2f} USDT</b> "
            f"(~{monto_bs_est:,} Bs.) con tus filtros actuales.\n<i>Detalle:</i> {html.escape(str(exc))}"
        )

    mejor = res["mejor"]
    tasa_mejor = mejor["price"]
    tasa_mediana = res["mediana"]
    bs_mejor = cantidad_usdt * tasa_mejor
    bs_mediana = cantidad_usdt * tasa_mediana
    stats_s = calcular_estadisticas(
        filas, "p2p_sell_mediana", tasa_mejor, cfg["window_days"], cfg["intraday_hours"], now_utc
    )
    ver = etiqueta_veredicto(stats_s, cfg, es_compra=False)
    link = BINANCE_AD_URL.format(adv_no=mejor["adv_no"])
    bancos = ", ".join(cfg["pay_types"]) if cfg["pay_types"] else "Todos"

    lineas = [
        f"<b>🔴 Vender {cantidad_usdt:,.2f} USDT</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET · {html.escape(bancos)}",
        "",
        f"📌 <b>Veredicto ({cfg['window_days']}d): {html.escape(ver)}</b>",
        f"💵 <b>Mejor tasa para tu monto:</b> {tasa_mejor:,.2f} Bs./USDT",
        f"💰 <b>Recibirías aprox.:</b> <b>{bs_mejor:,.2f} Bs.</b>",
        f"📊 Mediana top {cfg['top_n_ads']}: {tasa_mediana:,.2f} Bs. ({bs_mediana:,.2f} Bs.)",
    ]
    if stats_s["n"] > 0:
        lineas.append(
            f"📈 Rango {cfg['window_days']}d: {stats_s['min']:,.2f}–{stats_s['max']:,.2f} Bs. (prom. {stats_s['media']:,.2f} | P{stats_s['percentil']:.0f})"
        )
    lg = linea_ganancia(tasa_mejor, mi_compra)
    if lg:
        gan_total = (tasa_mejor - mi_compra) * cantidad_usdt
        lineas.append(lg + f" · Total: <b>{gan_total:+,.2f} Bs.</b>")
    lineas.extend(
        [
            "",
            f"🔎 {html.escape(mejor['nick'])} ({mejor['finish_rate']*100:.1f}% / {mejor['order_count']} órd. · disp. {mejor['available_usdt']:,.1f} USDT)",
            f"🔗 <a href=\"{link}\">Abrir anuncio en Binance P2P</a>",
        ]
    )
    return "\n".join(lineas)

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
    ver_b = etiqueta_veredicto(stats_b, cfg, es_compra=True)
    ver_s = etiqueta_veredicto(stats_s, cfg, es_compra=False)
    diff_buy_pct = ((precio_eval - buy_actual) / buy_actual) * 100.0 if buy_actual > 0 else 0.0
    diff_sell_pct = ((precio_eval - sell_actual) / sell_actual) * 100.0 if sell_actual > 0 else 0.0

    lineas = [
        f"<b>🧮 Evaluación de {precio_eval:,.2f} Bs.</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET",
        "",
        f"• Si <b>COMPRAS</b> a {precio_eval:,.2f} Bs.: <b>{html.escape(ver_b)}</b>",
    ]
    if stats_b["n"] > 0:
        lineas.append(
            f"   P{stats_b['percentil']:.0f} en {cfg['window_days']}d | prom. {stats_b['media']:,.2f} Bs. | vs P2P actual: {diff_buy_pct:+.2f}%"
        )
    lineas.append(f"• Si <b>VENDES</b> a {precio_eval:,.2f} Bs.: <b>{html.escape(ver_s)}</b>")
    if stats_s["n"] > 0:
        lineas.append(
            f"   P{stats_s['percentil']:.0f} en {cfg['window_days']}d | prom. {stats_s['media']:,.2f} Bs. | vs P2P actual: {diff_sell_pct:+.2f}%"
        )

    lineas.extend(
        [
            "",
            f"📌 <b>P2P en vivo:</b> Compra {buy_actual:,.2f} | Venta {sell_actual:,.2f} Bs.",
        ]
    )
    if stats_b["n"] > 0:
        lineas.append(
            f"📊 Rango {cfg['window_days']}d ({stats_b['n']} muestras): Compra {stats_b['min']:,.2f}–{stats_b['max']:,.2f} | Venta {stats_s['min']:,.2f}–{stats_s['max']:,.2f} Bs."
        )
    return "\n".join(lineas)


def linea_ganancia(precio_venta: float, mi_compra: Optional[float]) -> Optional[str]:
    if mi_compra is None or mi_compra <= 0:
        return None
    diff_bs = precio_venta - mi_compra
    diff_pct = (diff_bs / mi_compra) * 100.0
    icono = "🟢" if diff_bs >= 0 else "🔴"
    return (
        f"{icono} <b>Tu ganancia vs compra ({mi_compra:,.2f} Bs.):</b> "
        f"{diff_bs:+,.2f} Bs./USDT ({diff_pct:+.2f}%)"
    )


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
        "<b>⏰ Mejores horas (Pago Móvil / BDV)</b>",
        f"🕒 {now_vet.strftime('%Y-%m-%d %H:%M')} VET · {len(filas)} muestras totales",
    ]
    if len(filas) < 96:
        lineas.append("<i>Nota: aún hay menos de 1–2 días de datos; será más confiable tras 1–2 semanas.</i>")

    lineas.append("")
    lineas.append("🟢 <b>Horas más baratas para COMPRAR:</b>")
    for h, prom, n in horas_buy[:3]:
        lineas.append(f"   • {h:02d}:00–{h:02d}:59 VET — prom. {prom:,.2f} Bs. ({n} muest.)")
    if not horas_buy:
        lineas.append("   • Sin datos suficientes")

    lineas.append("")
    lineas.append("🔴 <b>Horas más caras para VENDER:</b>")
    for h, prom, n in horas_sell[:3]:
        lineas.append(f"   • {h:02d}:00–{h:02d}:59 VET — prom. {prom:,.2f} Bs. ({n} muest.)")
    if not horas_sell:
        lineas.append("   • Sin datos suficientes")

    return "\n".join(lineas)

def formatear_ayuda(cfg: Dict[str, Any]) -> str:
    bancos_txt = ", ".join(cfg["pay_types"]) if cfg["pay_types"] else "Todos"
    horario_txt = (
        f"{cfg['alert_start_vet'].strftime('%H:%M')}–"
        f"{cfg['alert_end_vet'].strftime('%H:%M')} VET"
    )
    return "\n".join(
        [
            "<b>🤖 Comandos disponibles</b>",
            "",
            "• <b>/precio</b> — Vista rápida del mercado en vivo y veredicto",
            "• <b>/comprar 162300</b> — Monto en Bs. → cuántos USDT y si está barato/caro",
            "• <b>/vender 150</b> — Cantidad en USDT → cuántos Bs. y si está caro/barato",
            "• <b>/tasa 1120</b> — Evalúa una tasa puntual por 1 USDT",
            "• <b>/rango</b> — Mínimo, promedio y máximo (24h, 3d y 7d)",
            "• <b>/grafico</b> — Gráfico PNG de los últimos 3 días",
            "• <b>/horas</b> — Horas históricamente más baratas y más caras",
            "• <b>/compre 1120</b> — Guarda tu precio de compra para ver tu ganancia",
            "• <b>/ayuda</b> — Ver esta lista y los filtros activos",
            "",
            "<i>Nota: los comandos se responden en la siguiente corrida automática (cada ~15 min).</i>",
            "",
            f"<b>Filtros activos:</b> {cfg['monto_bs']:,} Bs. | {html.escape(bancos_txt)}",
            f"<b>Alertas:</b> {horario_txt} | Ventana {cfg['window_days']}d | Spread ≤ {cfg['max_spread_pct']:.1f}%",
        ]
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Monitor Binance P2P USDT/VES con alertas de compra/venta y comandos Telegram."
    )
    parser.add_argument(
        "--list-pay-types",
        action="store_true",
        help="Lista los códigos exactos de métodos de pago en Binance P2P (VES).",
    )
    parser.add_argument(
        "--force-report",
        action="store_true",
        help="Envía un reporte inmediato aunque no haya alerta o sea fuera de horario.",
    )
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
        filas,
        "p2p_buy_mediana",
        buy["mediana"],
        cfg["window_days"],
        cfg["intraday_hours"],
        now_utc,
    )
    stats_sell = calcular_estadisticas(
        filas,
        "p2p_sell_mediana",
        sell["mediana"],
        cfg["window_days"],
        cfg["intraday_hours"],
        now_utc,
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

    # 1. Revisar comandos enviados por el usuario en Telegram (/precio, /rango, /ayuda)
    comandos_pendientes: List[str] = []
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
    horario_ok = en_horario_alertas(
        now_vet, cfg["alert_start_vet"], cfg["alert_end_vet"]
    )

    es_compra_barata, razones_buy = evaluar_compra_barata(
        buy["mediana"], stats_buy, cfg
    )
    es_venta_cara, razones_sell = evaluar_venta_cara(
        sell["mediana"], stats_sell, cfg
    )

    # Conteo de lecturas seguidas (anti-mecha: primera vs confirmada)
    if es_compra_barata and spread_sano:
        hits_buy = int(estado.get("consecutive_buy_hits", 0)) + 1
    else:
        hits_buy = 0
    estado["consecutive_buy_hits"] = hits_buy

    if es_venta_cara and spread_sano:
        hits_sell = int(estado.get("consecutive_sell_hits", 0)) + 1
    else:
        hits_sell = 0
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
        and not en_cooldown(
            estado.get("last_heartbeat_utc"), cfg["heartbeat_hours"] * 60, now_utc
        )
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
        etq_buy = "CONFIRMADA" if enviar_buy_conf else "PRIMERA"
        msg_buy = formatear_alerta_lado(
            lado="BUY",
            razones=razones_buy,
            now_vet=now_vet,
            buy=buy,
            sell=sell,
            spread_pct=spread_pct,
            stats=stats_buy,
            cfg=cfg,
            estado_confirmacion=etq_buy,
        )
        mensajes_enviados.append(msg_buy)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_buy)
            if enviar_buy_conf:
                estado["last_buy_alert_utc"] = now_utc.isoformat()
                estado["last_heartbeat_utc"] = now_utc.isoformat()

    if enviar_sell_1 or enviar_sell_conf:
        etq_sell = "CONFIRMADA" if enviar_sell_conf else "PRIMERA"
        msg_sell = formatear_alerta_lado(
            lado="SELL",
            razones=razones_sell,
            now_vet=now_vet,
            buy=buy,
            sell=sell,
            spread_pct=spread_pct,
            stats=stats_sell,
            cfg=cfg,
            estado_confirmacion=etq_sell,
            mi_compra=mi_compra_activa,
        )
        mensajes_enviados.append(msg_sell)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_sell)
            if enviar_sell_conf:
                estado["last_sell_alert_utc"] = now_utc.isoformat()
                estado["last_heartbeat_utc"] = now_utc.isoformat()

    # Responder comandos del usuario aunque sea fuera de horario
    ya_envio_precio = False
    for cmd, arg_precio in comandos_pendientes:
        if cmd == "/grafico":
            cap = (
                f"📈 <b>USDT/VES últimos {cfg['window_days']}d</b> · "
                f"Compra <b>{buy['mediana']:,.2f}</b> | Venta <b>{sell['mediana']:,.2f}</b> Bs."
            )
            enviar_grafico_si_hay(cap)
            mensajes_enviados.append("[grafico_3d.png]")
            continue
        elif cmd == "/comprar":
            if arg_precio is not None:
                msg_cmd = formatear_consulta_comprar(
                    monto_bs=arg_precio,
                    filas=filas,
                    now_utc=now_utc,
                    now_vet=now_vet,
                    cfg=cfg,
                )
            else:
                msg_cmd = "ℹ️ Indica tu monto en bolívares. Ejemplo: <b>/comprar 162300</b>"
        elif cmd == "/vender":
            if arg_precio is not None:
                msg_cmd = formatear_consulta_vender(
                    cantidad_usdt=arg_precio,
                    tasa_ref=sell["mediana"],
                    filas=filas,
                    now_utc=now_utc,
                    now_vet=now_vet,
                    cfg=cfg,
                    mi_compra=mi_compra_activa,
                )
            else:
                msg_cmd = "ℹ️ Indica cuántos USDT quieres vender. Ejemplo: <b>/vender 150</b>"
        elif cmd == "/tasa":
            if arg_precio is not None:
                msg_cmd = formatear_evaluacion_precio(
                    precio_eval=arg_precio,
                    filas=filas,
                    now_utc=now_utc,
                    now_vet=now_vet,
                    buy_actual=buy["mediana"],
                    sell_actual=sell["mediana"],
                    cfg=cfg,
                )
            else:
                msg_cmd = "ℹ️ Indica la tasa por 1 USDT. Ejemplo: <b>/tasa 1120</b>"
        elif cmd == "/precio":
            msg_cmd = formatear_resumen(
                titulo="📋 Consulta /precio USDT/VES (Binance P2P)",
                now_vet=now_vet,
                buy=buy,
                sell=sell,
                spread_pct=spread_pct,
                stats_buy=stats_buy,
                stats_sell=stats_sell,
                cfg=cfg,
                mi_compra=mi_compra_activa,
            )
            ya_envio_precio = True
        elif cmd == "/rango":
            msg_cmd = formatear_rangos(
                filas=filas,
                now_utc=now_utc,
                now_vet=now_vet,
                buy_actual=buy["mediana"],
                sell_actual=sell["mediana"],
            )
        elif cmd == "/horas":
            msg_cmd = formatear_mejores_horas(filas=filas, now_vet=now_vet, cfg=cfg)
        elif cmd == "/compre":
            if arg_precio is not None:
                estado["mi_precio_compra"] = round(arg_precio, 4)
                mi_compra_activa = round(arg_precio, 4)
                lg = linea_ganancia(sell["mediana"], mi_compra_activa) or ""
                msg_cmd = (
                    f"💾 <b>Precio de compra guardado:</b> {mi_compra_activa:,.2f} Bs.\n"
                    f"Venta P2P actual: {sell['mediana']:,.2f} Bs.\n{lg}"
                )
            else:
                if mi_compra_activa is not None:
                    lg = linea_ganancia(sell["mediana"], mi_compra_activa) or ""
                    msg_cmd = (
                        f"📌 <b>Tu precio de compra actual:</b> {mi_compra_activa:,.2f} Bs.\n{lg}\n"
                        f"<i>Para cambiarlo envía:</i> /compre 1120"
                    )
                else:
                    msg_cmd = "ℹ️ No tienes un precio de compra guardado. Envía por ejemplo: <b>/compre 1120</b>"
        else:
            msg_cmd = formatear_ayuda(cfg)

        mensajes_enviados.append(msg_cmd)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_cmd)

    if not ya_envio_precio and not mensajes_enviados and (args.force_report or debe_enviar_heartbeat):
        titulo = (
            "📋 Reporte actual USDT/VES (Binance P2P)"
            if args.force_report
            else "📋 Resumen diario USDT/VES (Binance P2P)"
        )
        msg_resumen = formatear_resumen(
            titulo=titulo,
            now_vet=now_vet,
            buy=buy,
            sell=sell,
            spread_pct=spread_pct,
            stats_buy=stats_buy,
            stats_sell=stats_sell,
            cfg=cfg,
            mi_compra=mi_compra_activa,
        )
        mensajes_enviados.append(msg_resumen)
        if not cfg["dry_run"]:
            enviar_telegram(cfg["telegram_token"], cfg["telegram_chat_id"], msg_resumen)
            cap = (
                f"📈 <b>USDT/VES últimos {cfg['window_days']}d</b> · "
                f"Compra <b>{buy['mediana']:,.2f}</b> | Venta <b>{sell['mediana']:,.2f}</b> Bs."
            )
            enviar_grafico_si_hay(cap)
            estado["last_heartbeat_utc"] = now_utc.isoformat()

    if mensajes_enviados and cfg["dry_run"]:
        for m in mensajes_enviados:
            print("\n--- DRY RUN (no enviado a Telegram) ---")
            print(m)

    guardar_estado(estado)
    return 0


if __name__ == "__main__":
    sys.exit(main())
