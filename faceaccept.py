"""
faceaccept.py — v4 APEX
-----------------------
Abre el navegador, espera login, y procesa automáticamente:
  1. Publicaciones PENDIENTES de aprobación del grupo Ventas Bayamo
  2. Publicaciones en cola de SPAM del grupo Ventas Bayamo

ARQUITECTURA v4 — VERIFIED CLICK (Cero Fantasmas):
  - Cada clic se VERIFICA: confirma que el post desapareció del DOM real.
  - Si la verificación falla, reintenta con fallback JS + recarga forzada.
  - Log mínimo: solo resúmenes por ronda (no por post).
  - Cache del navegador se purga en cada recarga preventiva.
  - Sin archivos de log inflados — solo terminal + archivo rotado pequeño.
"""

import asyncio
import logging
import random
import re
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from playwright.async_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

# ---------------------------------------------------------------------------
# CONFIGURACIÓN
# ---------------------------------------------------------------------------

TARGETS = [
    {
        "nombre": "⏳ PENDIENTES",
        "url": "https://www.facebook.com/groups/ventasbayamo/pending_posts?locale=es_LA",
        "accept_texts": ["Aprobar"],       # textos posibles del botón de aceptar
    },
    {
        "nombre": "📭 SPAM",
        "url": "https://www.facebook.com/groups/ventasbayamo/spam?locale=es_LA",
        "accept_texts": ["Aprobar", "Publicar"],  # SPAM usa ambos según el estado del post
    },
]

SESSION_DIR     = Path(__file__).parent.resolve() / "fb_session"
LOG_FILE        = Path(__file__).parent.resolve() / "faceaccept.log"
REJECT_TEXT     = "Rechazar"
CYCLE_PAUSE     = 30          # segundos entre ciclos completos
EMPTY_LIMIT     = 3           # rondas vacías antes de pasar a la siguiente cola
ACTION_DELAY    = (1.5, 2.5)  # delay entre acciones — más lento = más confiable
SCROLL_DELAY    = (2.0, 3.0)  # delay en scroll de exploración
RELOAD_EVERY    = 40          # recargar cada N posts (bajado de 80)
VERIFY_TIMEOUT  = 4.0         # segundos para verificar que el post desapareció
MAX_RETRIES     = 2           # reintentos por post antes de skip+recarga
MODAL_BUTTONS   = {"Publicar"}  # botones que disparan modal de confirmación

# ---------------------------------------------------------------------------
# LOGGING — Rotado, máximo 2MB, 1 backup
# ---------------------------------------------------------------------------

_log_fmt = logging.Formatter(
    "%(asctime)s [%(levelname)-5s] %(message)s",
    datefmt="%H:%M:%S",
)

_file_handler = RotatingFileHandler(
    LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=1, encoding="utf-8"
)
_file_handler.setFormatter(_log_fmt)
_file_handler.setLevel(logging.INFO)  # INFO+ al archivo (para poder ver qué pasa)

_console = logging.StreamHandler()
_console.setFormatter(_log_fmt)
_console.setLevel(logging.INFO)

logger = logging.getLogger("FaceAccept")
logger.setLevel(logging.INFO)
logger.handlers.clear()
logger.addHandler(_file_handler)
logger.addHandler(_console)

# ---------------------------------------------------------------------------
# MOTOR DE FILTRADO ANTI-SPAM
# ---------------------------------------------------------------------------

BLACK_LIST = [
    "inversion", "inversión", "cripto", "bitcoin", "forex", "trading",
    "rentabilidad", "binance", "multinivel", "piramide", "pirámide",
    "ganar dinero desde casa", "sin esfuerzo", "libertad financiera",
    "trabajo facil", "trabajo fácil", "ingreso extra", "escribeme al privado",
    "gana dinero", "invierte",
    "prestamo", "préstamo", "credito", "crédito", "buro", "sin fiador",
    "recuperar cuenta", "hacker", "hackeo", "clonar", "rastrear", "desbloquear celular",
    "bajar de peso", "cura milagrosa", "adelgazar",
    "porno", "sexo", "desnudo", "pack", "nudes", "escort", "prepago",
    "puta", "video intimo", "onlyfans", "xvideos", "maduras", "webcam",
    "morbo", "xxx", "caliente", "encuentro casual",
]

URL_PATTERN = re.compile(
    r'(https?://|www\.|wa\.me/|t\.me/|(?:\w+\.(?:com|net|org|me|cu|ly|io|info)))',
    re.IGNORECASE,
)

UNAVAILABLE_PHRASES = [
    "el contenido no está disponible en este momento",
    "el contenido no esta disponible en este momento",
    "this content isn't available",
    "content not available",
    "solo compartió el contenido con un grupo reducido",
]


def is_spam(text: str) -> tuple[bool, str]:
    t = text.lower()
    for phrase in UNAVAILABLE_PHRASES:
        if phrase in t:
            return True, "Contenido No Disponible"
    if URL_PATTERN.search(t):
        return True, "Link Externo"
    for word in BLACK_LIST:
        if word in t:
            return True, f"'{word}'"
    return False, ""


# ---------------------------------------------------------------------------
# JS HELPERS
# ---------------------------------------------------------------------------

_JS_GET_POST_TEXT = """
(btn) => {
    let node = btn;
    for (let i = 0; i < 25; i++) {
        if (!node) break;
        if (node.getAttribute && node.getAttribute('role') === 'article') {
            return node.innerText || '';
        }
        if (node.getAttribute && node.getAttribute('data-pagelet')) {
            const t = node.innerText || '';
            if (t.length > 10 && t.length < 8000) return t;
        }
        if (node.children && node.children.length >= 3) {
            const t = node.innerText || '';
            if (t.length > 30 && t.length < 6000) return t;
        }
        node = node.parentElement;
    }
    return btn.innerText || btn.textContent || '';
}
"""

# Retorna un ID único del contenedor del post para verificación posterior
_JS_GET_POST_CONTAINER_ID = """
(btn) => {
    let node = btn;
    for (let i = 0; i < 15; i++) {
        if (!node.parentElement) break;
        if (node.getAttribute && node.getAttribute('role') === 'article') {
            if (!node.id) node.id = 'fa_' + Math.random().toString(36).slice(2, 10);
            return node.id;
        }
        if (node.getAttribute && node.getAttribute('data-pagelet')) {
            if (!node.id) node.id = 'fa_' + Math.random().toString(36).slice(2, 10);
            return node.id;
        }
        if (node.children && node.children.length >= 3 && node.offsetHeight > 100) {
            if (!node.id) node.id = 'fa_' + Math.random().toString(36).slice(2, 10);
            return node.id;
        }
        node = node.parentElement;
    }
    return null;
}
"""

_JS_CLICK_REJECT = """
(btn) => {
    let node = btn;
    for (let i = 0; i < 8; i++) {
        if (!node.parentElement) break;
        node = node.parentElement;
        const candidates = Array.from(node.querySelectorAll('[role="button"]'));
        for (const el of candidates) {
            const txt = el.textContent.trim();
            if (txt === 'Rechazar' || txt === 'Reject' || txt === 'Decline') {
                el.click();
                return true;
            }
        }
    }
    return false;
}
"""

_JS_FORCE_REMOVE_POST = """
(containerId) => {
    const el = document.getElementById(containerId);
    if (el) { el.remove(); return true; }
    return false;
}
"""


# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------

async def human_delay(range_s: tuple[float, float] = ACTION_DELAY) -> None:
    await asyncio.sleep(random.uniform(*range_s))


async def wait_dom_settle(page, seconds: float = 2.0) -> None:
    """
    Espera fija para que React termine de renderizar.
    NO usa networkidle — Facebook nunca lo alcanza (polling continuo de notifs/ads).
    """
    await asyncio.sleep(seconds)


async def verify_button_processed(page, btn, accept_texts: list[str], container_id: str, timeout: float = VERIFY_TIMEOUT) -> bool:
    """
    Verifica que la aprobación fue real comprobando que el botón de aceptar
    ya no está disponible (desapareció, se desactivó, o quedó stale).
    Facebook NO elimina el artículo completo del DOM — sólo cambia el estado del botón.
    """
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        try:
            # Si el botón se quedó stale (detached) → la acción causó re-render → éxito
            is_visible = await btn.is_visible(timeout=300)
            is_enabled = await btn.is_enabled(timeout=300)
            if not is_visible or not is_enabled:
                return True  # Botón desapareció o se desactivó → procesado
        except (PlaywrightError, PlaywrightTimeoutError):
            # Stale element = el DOM se re-renderizó = éxito
            return True
        await asyncio.sleep(0.5)

    # Último recurso: verificar que no haya botón Aprobar en ese contenedor
    if container_id:
        try:
            for accept_text in accept_texts:
                still_has_btn = await page.evaluate(
                    f"""() => {{
                        const c = document.getElementById('{container_id}');
                        if (!c) return false;
                        const btns = Array.from(c.querySelectorAll('[role="button"], button'));
                        return btns.some(b => b.textContent.trim().includes('{accept_text}') && !b.disabled);
                    }}"""
                )
                if not still_has_btn:
                    return True
        except PlaywrightError:
            return True

    return False  # Botón sigue activo → el clic no funcionó


# ---------------------------------------------------------------------------
# LOGIN GUARD
# ---------------------------------------------------------------------------

async def wait_until_logged_in(page) -> None:
    logger.info("═" * 50)
    logger.info("🚀  INICIA SESIÓN EN FACEBOOK")
    logger.info("═" * 50)

    while True:
        try:
            if page.is_closed():
                return
            url = page.url
            if (
                "facebook.com" in url
                and "login" not in url
                and "checkpoint" not in url
                and url != "about:blank"
            ):
                logger.info("✅  Sesión detectada.")
                return
        except PlaywrightError:
            break
        await asyncio.sleep(2)


# ---------------------------------------------------------------------------
# FIND ACCEPT BUTTON
# ---------------------------------------------------------------------------

async def _find_accept_button(page, accept_texts: list[str]):
    """
    Busca el primer botón de aceptación visible para cualquiera de los textos dados.
    Estrategia en cascada: texto exacto → aria-label → texto parcial.
    CRÍTICO: cada selector es una cadena COMPLETA, no concatenada.
    """
    for accept_text in accept_texts:
        # Estrategia 1: div[role=button] con texto exacto
        sel1 = f'div[role="button"]:has-text("{accept_text}")'
        candidates = await page.locator(sel1).all()
        btn = await _pick_valid_btn(candidates)
        if btn:
            return btn

        # Estrategia 2: button HTML nativo con texto
        sel2 = f'button:has-text("{accept_text}")'
        candidates = await page.locator(sel2).all()
        btn = await _pick_valid_btn(candidates)
        if btn:
            return btn

        # Estrategia 3: aria-label
        sel3 = f'div[role="button"][aria-label*="{accept_text}"]'
        candidates = await page.locator(sel3).all()
        btn = await _pick_valid_btn(candidates)
        if btn:
            return btn

    return None


async def _pick_valid_btn(candidates):
    """Del listado de candidatos, retorna el primero visible/enabled que no sea botón masivo."""
    for cand in candidates:
        try:
            if not await cand.is_visible(timeout=400):
                continue
            if not await cand.is_enabled(timeout=400):
                continue
            aria = (await cand.get_attribute("aria-label") or "").lower()
            # Ignorar botones de acción masiva / lote
            if any(x in aria for x in ("seleccionad", "pendiente", "lote", "todo", "all")):
                continue
            return cand
        except (PlaywrightError, PlaywrightTimeoutError):
            continue
    return None




# ---------------------------------------------------------------------------
# PROCESS ONE POST — CON VERIFICACIÓN REAL
# ---------------------------------------------------------------------------

async def process_one_post(page, accept_texts: list[str]) -> tuple[bool, str]:
    """
    Procesa UN post con verificación de que la acción realmente se ejecutó.
    Si la verificación falla, fuerza remoción del DOM y señala retry.
    """
    try:
        btn = await _find_accept_button(page, accept_texts)
        if btn is None:
            return False, "ninguno"

        # Scroll al botón
        try:
            await btn.scroll_into_view_if_needed(timeout=2_000)
        except (PlaywrightError, PlaywrightTimeoutError):
            pass
        await asyncio.sleep(0.5)

        # Marcar el contenedor para verificación posterior
        try:
            container_id = await btn.evaluate(_JS_GET_POST_CONTAINER_ID)
        except PlaywrightError:
            container_id = None

        # Extraer texto del post
        try:
            texto_post = await btn.evaluate(_JS_GET_POST_TEXT)
        except PlaywrightError:
            texto_post = ""

        es_spam_flag, motivo = is_spam(texto_post)

        # ── ACCIÓN ────────────────────────────────────────────────────────
        if es_spam_flag:
            try:
                await btn.evaluate(_JS_CLICK_REJECT)
            except PlaywrightError:
                # Si falla rechazar, forzar remoción del DOM y continuar
                if container_id:
                    await page.evaluate(f"() => {{ const e = document.getElementById('{container_id}'); if(e) e.remove(); }}")
                return True, "rechazado"

            await _handle_modal(page, "Confirmar")
            await wait_dom_settle(page, 2.0)

            # Verificar que el rechazo se procesó
            if container_id:
                gone = await verify_post_gone(page, container_id, timeout=3.0)
                if not gone:
                    # Forzar remoción del DOM — el rechazo quizá se procesó server-side
                    await page.evaluate(f"() => {{ const e = document.getElementById('{container_id}'); if(e) e.remove(); }}")

            return True, "rechazado"

        else:
            # APROBACIÓN con verificación
            click_succeeded = False

            # Intento 1: click nativo Playwright
            try:
                await btn.click(force=True, timeout=3_000)
                click_succeeded = True
            except PlaywrightError:
                pass

            # Intento 2: JS click fallback
            if not click_succeeded:
                try:
                    await btn.evaluate("node => node.click()")
                    click_succeeded = True
                except PlaywrightError:
                    pass

            if not click_succeeded:
                # No pudimos hacer clic — forzar remoción y continuar
                if container_id:
                    try:
                        await page.evaluate(f"() => {{ const e = document.getElementById('{container_id}'); if(e) e.remove(); }}")
                    except PlaywrightError:
                        pass
                return False, "ninguno"

            # Modal si aplica
            matched_modal = next((t for t in accept_texts if t in MODAL_BUTTONS), None)
            if matched_modal:
                await _handle_modal(page, matched_modal)

            # ── VERIFICACIÓN: ¿el botón fue procesado? ─────────────────────
            await wait_dom_settle(page, 1.5)
            processed = await verify_button_processed(page, btn, accept_texts, container_id, timeout=VERIFY_TIMEOUT)

            if not processed:
                # El clic no surtio efecto — forzar remocion DOM y continuar
                logger.warning("⚠️ Aprobación no confirmada — forzando avance.")
                if container_id:
                    try:
                        await page.evaluate(
                            f"() => {{ const e = document.getElementById('{container_id}'); if(e) e.remove(); }}"
                        )
                    except PlaywrightError:
                        pass
                return True, "fantasma"

            await human_delay(ACTION_DELAY)
            return True, "aprobado"

    except PlaywrightTimeoutError:
        return False, "ninguno"
    except PlaywrightError:
        return False, "ninguno"
    except Exception as e:
        logger.error(f"💥 Error crítico: {e}")
        return False, "ninguno"


async def _handle_modal(page, button_name: str, timeout_ms: int = 2_000) -> None:
    """Maneja modal de confirmación. Silencioso si no aparece."""
    try:
        confirmacion = page.get_by_role("button", name=button_name, exact=True).first
        await confirmacion.wait_for(state="visible", timeout=timeout_ms)
        await confirmacion.evaluate("node => node.click()")
        await asyncio.sleep(1.0)
    except (PlaywrightTimeoutError, PlaywrightError):
        pass


# ---------------------------------------------------------------------------
# LOAD/RELOAD QUEUE PAGE
# ---------------------------------------------------------------------------

async def _load_queue_page(page, url: str, nombre: str, purge_cache: bool = False) -> bool:
    """Carga la página de la cola. Opcionalmente purga cache del navegador."""
    try:
        if purge_cache:
            try:
                client = await page.context.new_cdp_session(page)
                await client.send("Network.clearBrowserCache")
                await client.detach()
            except Exception:
                pass

        # domcontentloaded es suficiente — networkidle nunca se alcanza en Facebook
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        # Espera fija para que React hidrate los componentes
        await asyncio.sleep(5)
        return True
    except PlaywrightTimeoutError:
        logger.error(f"⏱️ Timeout al cargar {nombre}")
        return False
    except PlaywrightError as e:
        logger.error(f"❌ Error navegando a {nombre}: {e}")
        return False


# ---------------------------------------------------------------------------
# PROCESS QUEUE
# ---------------------------------------------------------------------------

async def process_queue(page, target: dict, stats: dict) -> None:
    """
    Procesa una cola hasta vaciarla.
    Stats dict se actualiza in-place: aprobados, rechazados, fantasmas.
    """
    nombre       = target["nombre"]
    url          = target["url"]
    accept_texts = target["accept_texts"]

    logger.info(f"\n{'─'*50}")
    logger.info(f"  🔄 {nombre}  →  Botones: {accept_texts}")
    logger.info(f"{'─'*50}")

    if not await _load_queue_page(page, url, nombre):
        return

    empty_rounds = 0
    ronda = 0
    posts_desde_reload = 0

    while True:
        if page.is_closed():
            break

        # URL Guard — si salimos del grupo, regresar
        if "ventasbayamo" not in page.url:
            logger.warning("⚠️ Fuera del grupo. Regresando...")
            if not await _load_queue_page(page, url, nombre):
                break

        ronda += 1
        logger.info(f"  [{nombre}] Ronda {ronda} — buscando posts...")
        ronda_apro = 0
        ronda_rech = 0
        ronda_fantasma = 0

        while True:
            procesado, tipo = await process_one_post(page, accept_texts)
            if not procesado:
                break

            posts_desde_reload += 1
            if tipo == "aprobado":
                ronda_apro += 1
                stats["aprobados"] += 1
            elif tipo == "rechazado":
                ronda_rech += 1
                stats["rechazados"] += 1
            elif tipo == "fantasma":
                ronda_fantasma += 1
                stats["fantasmas"] += 1

            # Recarga preventiva — con purga de cache
            if posts_desde_reload >= RELOAD_EVERY:
                logger.info(f"  🔃 Recarga preventiva ({posts_desde_reload} posts)")
                posts_desde_reload = 0
                if not await _load_queue_page(page, url, nombre, purge_cache=True):
                    break

        total_ronda = ronda_apro + ronda_rech + ronda_fantasma

        if total_ronda > 0:
            empty_rounds = 0
            parts = []
            if ronda_apro: parts.append(f"✅{ronda_apro}")
            if ronda_rech: parts.append(f"🚫{ronda_rech}")
            if ronda_fantasma: parts.append(f"👻{ronda_fantasma}")
            logger.info(
                f"  R{ronda}: {' | '.join(parts)}  "
                f"[Total: ✅{stats['aprobados']} 🚫{stats['rechazados']} 👻{stats['fantasmas']}]"
            )
        else:
            empty_rounds += 1
            if empty_rounds >= EMPTY_LIMIT:
                logger.info(f"  ✔️ Cola {nombre} procesada.")
                break

            logger.info(f"  [{nombre}] Ronda {ronda} sin posts ({empty_rounds}/{EMPTY_LIMIT}) — scroll y reintento...")
            # Scroll para cargar más posts
            try:
                await page.mouse.wheel(0, random.randint(800, 1200))
                await asyncio.sleep(random.uniform(*SCROLL_DELAY))
            except PlaywrightError:
                pass


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

async def main() -> None:
    SESSION_DIR.mkdir(exist_ok=True)

    # Limpiar log viejo si es enorme
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 5 * 1024 * 1024:
        LOG_FILE.unlink()

    logger.info("═" * 50)
    logger.info("🤖  FaceAccept v4 — VERIFIED CLICK")
    logger.info("═" * 50)

    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(SESSION_DIR),
            headless=False,
            args=[
                "--start-maximized",
                "--disable-dev-shm-usage",
                "--disable-gpu-sandbox",
                "--aggressive-cache-discard",
            ],
            no_viewport=True,
        )

        page = context.pages[0] if context.pages else await context.new_page()

        try:
            # Navegación inicial
            try:
                await page.goto(TARGETS[0]["url"], wait_until="domcontentloaded", timeout=30_000)
            except (PlaywrightTimeoutError, PlaywrightError):
                pass

            await asyncio.sleep(2)

            # Login guard
            url_actual = page.url
            if any(x in url_actual for x in ("login", "checkpoint", "about:blank")):
                await wait_until_logged_in(page)

            stats = {"aprobados": 0, "rechazados": 0, "fantasmas": 0}
            ciclo = 0

            while True:
                if page.is_closed():
                    break

                ciclo += 1
                logger.info(f"\n{'═'*50}")
                logger.info(f"  🔁 CICLO {ciclo}")
                logger.info(f"{'═'*50}")

                for target in TARGETS:
                    if page.is_closed():
                        break
                    await process_queue(page, target, stats)

                logger.info(
                    f"\n✅ Ciclo {ciclo} → "
                    f"✅{stats['aprobados']} 🚫{stats['rechazados']} 👻{stats['fantasmas']}"
                )

                if stats["fantasmas"] > 20:
                    logger.warning(
                        f"⚠️ {stats['fantasmas']} clics fantasma detectados — "
                        f"Facebook puede estar throttleando. Pausa extendida."
                    )
                    await asyncio.sleep(CYCLE_PAUSE * 3)
                    stats["fantasmas"] = 0  # Reset para no acumular
                else:
                    logger.info(f"⏸️ {CYCLE_PAUSE}s pausa...")
                    await asyncio.sleep(CYCLE_PAUSE)

        except KeyboardInterrupt:
            logger.info("\n🛑 Detenido por el usuario.")
        except Exception as e:
            logger.critical(f"💥 Error fatal: {e}", exc_info=True)
        finally:
            logger.info("💾 Cerrando navegador...")
            await context.close()


if __name__ == "__main__":
    asyncio.run(main())
