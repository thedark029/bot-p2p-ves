# Bot de Alertas Binance P2P (USDT/VES)

Monitorea el precio real de compra y venta de **USDT/VES** en Binance P2P (filtrado por comerciantes verificados, **Pago Móvil** y **Banco de Venezuela**) y te envía alertas automáticas a Telegram cuando entra en zona **barata para comprar** o **cara para vender**, sin depender del BCV.

## Qué hace actualmente

- **Solo Binance P2P (USDT/VES):** consulta ambos lados (`BUY` y `SELL`) usando la mediana de los 5 mejores anuncios válidos (`monthFinishRate >= 95%`, `monthOrderCount >= 30`, `MIN_USDT_AVAILABLE >= 50`).
- **Alertas automáticas inteligentes:**
  - **🟢 Compra barata:** percentil ≤ 15% o Z-score ≤ -1,50 en la ventana de **3 días**, caída rápida **≥ 1,5% en 6 horas**, o un precio objetivo fijo (`PRECIO_COMPRA_OBJETIVO`).
  - **🔴 Venta cara:** percentil ≥ 85% o Z-score ≥ +1,50 en la ventana de **3 días**, subida rápida **≥ 1,5% en 6 horas**, o un precio objetivo fijo (`PRECIO_VENTA_OBJETIVO`).
  - **Confirmación anti-mecha (2 lecturas seguidas):** la 1.ª lectura se marca como `⚡ 1.ª lectura (posible)` y la 2.ª seguida como `✅ CONFIRMADA (2/2 seguidas)` activando el *cooldown* de 3 horas.
- **Filtros anti-ruido:** alertas automáticas solo entre **07:30 y 22:30 VET**, con **spread compra/venta ≤ 3,5%**.
- **Resumen diario automático con gráfico PNG:** cada 24 horas sin alertas adjunta un gráfico oscuro de los últimos 3 días con las bandas de zona barata y cara (`matplotlib`).
- **Ejecución puntual con `cron-job.org`:** el workflow usa únicamente `workflow_dispatch` para ser disparado cada 15 minutos desde `cron-job.org`.
- **Histórico persistente:** guarda hasta 60 días de lecturas en `data/historico_p2p.csv` y el estado (rachas, *cooldowns*, offset de Telegram y precio de compra) en `data/state.json`.

## Comandos de Telegram

Responde exclusivamente a tu `CHAT_ID` en la siguiente corrida automática (cada ~15 min):

| Comando | Descripción |
| :--- | :--- |
| `/precio` | Vista rápida del mercado en vivo, spread, veredicto, ganancia vs tu compra y mejores anuncios. |
| `/comprar 162300` | Evalúa tu monto en **Bs.** en vivo: cuántos USDT recibirías, si está barato/normal/caro y enlace directo. |
| `/vender 150` | Evalúa tu cantidad en **USDT** en vivo: cuántos Bs. te pagarían, veredicto, ganancia total y enlace directo. |
| `/tasa 1120` | Evalúa una tasa puntual por **1 USDT** frente a los últimos 3 días. |
| `/rango` | Mínimo, promedio y máximo de **24h**, **3 días** y **7 días**. |
| `/grafico` | Envía el gráfico PNG de los últimos 3 días con las zonas de percentil. |
| `/horas` | Muestra las 3 horas históricamente más baratas para comprar y más caras para vender (VET). |
| `/compre 1120` | Guarda tu precio real de compra en Bs. para calcular tu ganancia/pérdida en Bs. y `%`. |
| `/ayuda` | Lista de comandos y filtros activos. |

## Configuración en GitHub Actions

### Secrets obligatorios (**Settings → Secrets and variables → Actions → Secrets**)
- `TELEGRAM_TOKEN` — token de tu bot creado con `@BotFather`.
- `CHAT_ID` — tu ID numérico de Telegram.

### Variables opcionales (**pestaña Variables**)
| Variable | Default | Uso |
| :--- | :--- | :--- |
| `MONTO_BS` | `10000` | Monto base en Bs. para el monitoreo automático. |
| `PAY_TYPES` | `PagoMovil,BancoDeVenezuela` | Métodos de pago separados por coma. |
| `MIN_USDT_AVAILABLE` | `50` | Liquidez mínima en USDT de los anuncios válidos. |
| `MI_PRECIO_COMPRA` | *(vacío)* | Tasa de compra en Bs. (también se puede fijar con `/compre`). |
| `WINDOW_DAYS` | `3` | Días de la ventana móvil para percentiles y Z-score. |
| `MIN_SAMPLES_FOR_STATS` | `12` | Muestras mínimas antes de activar alertas estadísticas. |
| `PERCENTIL_COMPRA` / `ZSCORE_COMPRA` | `15` / `-1.5` | Umbrales de compra barata. |
| `PERCENTIL_VENTA` / `ZSCORE_VENTA` | `85` / `1.5` | Umbrales de venta cara. |
| `PRECIO_COMPRA_OBJETIVO` / `PRECIO_VENTA_OBJETIVO` | *(vacío)* | Objetivos fijos opcionales en Bs./USDT. |
| `INTRADAY_HOURS` / `INTRADAY_DROP_PCT` / `INTRADAY_RISE_PCT` | `6` / `1.5` / `1.5` | Detector de caídas o subidas rápidas intradiarias. |
| `MAX_SPREAD_PCT` | `3.5` | Spread máximo sano para permitir alertas. |
| `ALERT_START_VET` / `ALERT_END_VET` | `07:30` / `22:30` | Horario operativo de alertas automáticas (VET). |
| `COOLDOWN_MINUTES` | `180` | Espera mínima entre alertas confirmadas del mismo lado. |
| `HEARTBEAT_HOURS` | `24` | Frecuencia del resumen diario automático (`0` para desactivar). |

## Ejecución automática (`cron-job.org`)

Configura un cronjob cada **15 minutos** con método **`POST`** hacia:

```text
https://api.github.com/repos/thedark029/bot-p2p-ves/actions/workflows/p2p_monitor.yml/dispatches
```

- **Headers:** `Accept: application/vnd.github+json`, `Authorization: Bearer <GITHUB_PAT>` (fine-grained PAT con permiso `Actions: Read and write` sobre `bot-p2p-ves`), `X-GitHub-Api-Version: 2022-11-28`, `Content-Type: application/json`.
- **Body:** `{"ref": "main", "inputs": {"force_report": "false"}}`.

## Notas

- **No automatices compras ni transferencias bancarias:** el bot solo detecta ventanas de precio y entrega el enlace directo al anuncio verificado para operar manualmente.
- **Códigos de bancos:** puedes listar los `payTypes` exactos de Binance P2P para VES ejecutando `python monitor.py --list-pay-types`.
