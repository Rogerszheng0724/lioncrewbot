import asyncio
import calendar
import datetime as dt
import os
import queue
import random
import subprocess
import sys
import threading
from dataclasses import dataclass
from typing import List, Optional

import tkinter as tk
from tkinter import messagebox

from playwright.async_api import (
    async_playwright,
    Browser,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

LIONCREW_BASE_URL = "https://lioncrew.uni-lions.com.tw"
BONUS_MALL_PATH = "/bonus_malls/lioncrewrewardpoints"
CART_URL = f"{LIONCREW_BASE_URL}/cart"
CHECKOUT_BUTTON_TEXTS = ["立即結帳", "直接結帳", "前往結帳", "結帳"]
ADD_TO_CART_KEYWORDS = ["加入購物車"]
INTERNAL_NAV_SELECTORS = [
    "[role='tab']",
    "[data-bs-toggle='tab']",
    "[data-bs-toggle='pill']",
    ".nav-tabs .nav-link",
    ".nav-pills .nav-link",
    ".tabs button",
    ".tabs a",
    ".pagination a",
    ".pagination button",
]


def get_chrome_path() -> Optional[str]:
    """Attempt to find the path to the Google Chrome executable."""
    for path in (
        "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
        "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google\\Chrome\\Application\\chrome.exe"),
    ):
        if os.path.exists(path):
            return path
    return None


@dataclass
class BotConfig:
    target_time: dt.datetime
    keywords: List[str]
    refresh_interval: float
    cdp_port: int


class PurchaseBot:
    def __init__(
        self,
        config: BotConfig,
        stop_event: threading.Event,
        log_queue: "queue.Queue[str]",
    ) -> None:
        self._config = config
        self._stop_event = stop_event
        self._log_queue = log_queue

    def log(self, message: str) -> None:
        timestamp = dt.datetime.now().strftime("%H:%M:%S")
        self._log_queue.put(f"[{timestamp}] {message}")

    async def run(self) -> None:
        try:
            async with async_playwright() as playwright:
                await self._run_with_playwright(playwright)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.log(f"Bot error: {exc}")

    async def _run_with_playwright(self, playwright) -> None:
        await self._await_target_time()

        if self._stop_event.is_set():
            self.log("Cancelled before connecting to browser.")
            return

        remote_endpoint = f"http://127.0.0.1:{self._config.cdp_port}"
        try:
            browser: Browser = await playwright.chromium.connect_over_cdp(remote_endpoint)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.log(
                "Unable to attach to browser. Make sure Chrome/Edge was started with "
                f"--remote-debugging-port={self._config.cdp_port}."
            )
            return

        self.log("Connected to remote browser session.")

        try:
            pages = await self._locate_target_pages(browser)
            if not pages:
                self.log("Could not find any open tabs for lioncrew bonus mall.")
                return

            self.log(f"Located {len(pages)} bonus-mall tab(s). Starting refresh loop.")

            added_page = await self._refresh_until_available(pages)

            if not added_page:
                return

            await self._proceed_to_checkout(browser, added_page)
        finally:
            try:
                await browser.disconnect()
            except Exception:  # pylint: disable=broad-exception-caught
                pass

    async def _await_target_time(self) -> None:
        now = dt.datetime.now()
        if self._config.target_time <= now:
            self.log("Target time already reached. Starting immediately.")
            return

        self.log(f"Waiting until {self._config.target_time:%Y-%m-%d %H:%M:%S}...")
        while not self._stop_event.is_set():
            now = dt.datetime.now()
            if now >= self._config.target_time:
                break
            await asyncio.sleep(0.2)

    async def _locate_target_pages(self, browser: Browser) -> List[Page]:
        """Return all open pages that look like the bonus mall (same host/path).

        The site uses identical URLs for multiple tabs; we want to check all of them.
        """
        found_pages: List[Page] = []
        search_attempts = 0
        while not self._stop_event.is_set() and search_attempts < 120:
            found_pages.clear()
            for context in browser.contexts:
                for existing_page in context.pages:
                    try:
                        url = existing_page.url
                    except Exception:  # pylint: disable=broad-exception-caught
                        continue
                    if BONUS_MALL_PATH in url or url.startswith(LIONCREW_BASE_URL):
                        found_pages.append(existing_page)

            if found_pages:
                return found_pages

            search_attempts += 1
            await asyncio.sleep(0.5)
        return []

    async def _refresh_until_available(self, pages: List[Page]) -> Optional[Page]:
        """Iterate over all provided pages, refreshing each and attempting add-to-cart.

        Returns the Page that successfully clicked add-to-cart, or None.
        """
        attempt = 0
        pages_to_check = list(pages)
        while not self._stop_event.is_set():
            attempt += 1
            for page in pages_to_check:
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=10000)
                except PlaywrightTimeoutError:
                    self.log(
                        f"Reload timed out on page {page.url if hasattr(page, 'url') else '<unknown>'}. Retrying..."
                    )
                    continue
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    self.log(f"Reload failed on a page: {exc}")
                    continue

                if await self._attempt_add_to_cart_across_views(page):
                    return page

            self.log(f"Refresh attempt {attempt} finished for a tab.")
            await asyncio.sleep(0.2)

    async def _attempt_add_to_cart_on_current_view(self, page: Page) -> bool:
        script = """
        (payload) => {
            const { keywords, addToCartStrings } = payload;
            const lowerKeywords = keywords.map((k) => k.toLowerCase()).filter(Boolean);
            if (!lowerKeywords.length) {
                return false;
            }

            const matchesAddToCart = (element) => {
                if (!element) {
                    return false;
                }
                if (element.disabled) {
                    return false;
                }
                const ariaDisabled = element.getAttribute('aria-disabled');
                if (ariaDisabled && ariaDisabled.toLowerCase() === 'true') {
                    return false;
                }
                const className = (element.className || '').toLowerCase();
                if (className.includes('disabled') || className.includes('sold')) {
                    return false;
                }
                const text = (element.textContent || '').replace(/\s+/g, '').toLowerCase();
                if (!text) {
                    return false;
                }
                if (text.includes('售完') || text.includes('補貨中')) {
                    return false;
                }
                return addToCartStrings.some((needle) => text.includes(needle));
            };

            const walker = document.createTreeWalker(
                document.body,
                NodeFilter.SHOW_TEXT,
                {
                    acceptNode(node) {
                        const content = (node.textContent || '').toLowerCase();
                        if (!content.trim()) {
                            return NodeFilter.FILTER_SKIP;
                        }
                        return lowerKeywords.every((keyword) => content.includes(keyword))
                            ? NodeFilter.FILTER_ACCEPT
                            : NodeFilter.FILTER_SKIP;
                    },
                }
            );

            const seenContainers = new Set();
            let clicked = false;

            while (!clicked && walker.nextNode()) {
                const textNode = walker.currentNode;
                const parentElement = textNode.parentElement;
                if (!parentElement) {
                    continue;
                }

                let container = parentElement;
                let depth = 0;
                while (container && depth < 8) {
                    if (seenContainers.has(container)) {
                        break;
                    }

                    const containerText = (container.textContent || '').toLowerCase();
                    const containsAllKeywords = lowerKeywords.every((keyword) => containerText.includes(keyword));
                    if (!containsAllKeywords) {
                        container = container.parentElement;
                        depth += 1;
                        continue;
                    }

                    const addButton = Array.from(container.querySelectorAll('button, a')).find(matchesAddToCart);
                    if (addButton) {
                        const rect = addButton.getBoundingClientRect();
                        const styles = window.getComputedStyle(addButton);
                        const hidden = styles.visibility === 'hidden' || styles.display === 'none';
                        if (rect.width > 1 && rect.height > 1 && !hidden) {
                            addButton.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
                            clicked = true;
                            break;
                        }
                    }

                    seenContainers.add(container);
                    container = container.parentElement;
                    depth += 1;
                }
            }

            return clicked;
        }
        """
        try:
            found = await page.evaluate(
                script,
                {
                    "keywords": self._config.keywords,
                    "addToCartStrings": ADD_TO_CART_KEYWORDS,
                },
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.log(f"Add-to-cart script failed: {exc}")
            return False
        if found:
            await asyncio.sleep(0.8)
        return found

    async def _attempt_add_to_cart_across_views(self, page: Page) -> bool:
        """Search current view, then cycle through internal nav tabs/pagination."""

        if await self._scan_view_with_pagination(page):
            return True

        visited_keys = set()
        for selector in INTERNAL_NAV_SELECTORS:
            locator = page.locator(selector)
            try:
                count = await locator.count()
            except Exception as exc:
                self.log(f"Failed to query internal selector '{selector}': {exc}")
                continue

            for idx in range(count):
                candidate = locator.nth(idx)
                try:
                    is_visible = await candidate.is_visible()
                    is_enabled = await candidate.is_enabled()
                except Exception:
                    continue
                if not (is_visible and is_enabled):
                    continue

                text = ""
                try:
                    text = (await candidate.text_content()) or ""
                except Exception:
                    pass
                normalized = text.strip()

                classes = ""
                try:
                    classes = (await candidate.get_attribute("class")) or ""
                except Exception:
                    classes = ""
                aria_label = ""
                try:
                    aria_label = (await candidate.get_attribute("aria-label")) or ""
                except Exception:
                    aria_label = ""

                key = f"{selector}:{normalized}:{classes}:{idx}"
                if key in visited_keys:
                    continue
                visited_keys.add(key)

                lower_classes = classes.lower()
                lower_aria = aria_label.lower()
                if "prev" in lower_classes or "prev" in lower_aria:
                    continue
                if "next" in lower_classes or "next" in lower_aria:
                    continue
                if normalized and any(token in normalized for token in ("上一", "下一", "←", "→")):
                    continue

                try:
                    await candidate.click(timeout=1500)
                    self.log(f"Switched internal view via '{normalized or classes or selector}' (#{idx + 1}).")
                except Exception as exc:
                    self.log(f"Failed to click internal element '{normalized or classes or selector}': {exc}")
                    continue

                await page.wait_for_timeout(350)

                if await self._scan_view_with_pagination(page):
                    return True

        return False

    async def _scan_view_with_pagination(self, page: Page) -> bool:
        """Attempt add-to-cart on current view and advance pagination until exhausted."""

        max_steps = 50
        steps = 0
        while not self._stop_event.is_set() and steps < max_steps:
            if await self._attempt_add_to_cart_on_current_view(page):
                return True

            clicked_next = await self._click_next_pagination(page)
            if not clicked_next:
                break

            steps += 1
            await page.wait_for_timeout(350)

        return False

    async def _click_next_pagination(self, page: Page) -> bool:
        script = """
        () => {
            const candidates = Array.from(document.querySelectorAll('.pagination button, .pagination a, button.next, a.next'));
            const findNext = (el) => {
                const text = (el.textContent || '').trim();
                const className = (el.className || '').toLowerCase();
                const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                const disabled = el.hasAttribute('disabled') || el.getAttribute('aria-disabled') === 'true';
                if (disabled) {
                    return false;
                }
                if (className.includes('next')) {
                    return true;
                }
                if (aria.includes('next')) {
                    return true;
                }
                if (text.includes('下一')) {
                    return true;
                }
                if (/next/i.test(text)) {
                    return true;
                }
                return false;
            };

            const nextElement = candidates.find(findNext);
            if (nextElement) {
                nextElement.dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true }));
                return true;
            }
            return false;
        }
        """
        try:
            clicked = await page.evaluate(script)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.log(f"Next-page script failed: {exc}")
            return False
        if clicked:
            self.log("Moved to next pagination page.")
        return clicked

    async def _proceed_to_checkout(self, browser: Browser, current_page: Page) -> None:
        target_page = await self._locate_cart_page(browser, current_page)
        if target_page is None:
            self.log("Unable to locate the cart page. Please finish checkout manually.")
            return

        await target_page.bring_to_front()
        self.log("Cart page ready. Attempting to click checkout button.")

        for button_text in CHECKOUT_BUTTON_TEXTS:
            try:
                locator = target_page.get_by_role("button", name=button_text, exact=False)
                await locator.click(timeout=2000)
                self.log(f"Clicked checkout button: {button_text}")
                return
            except Exception:  # pylint: disable=broad-exception-caught
                continue

        for button_text in CHECKOUT_BUTTON_TEXTS:
            try:
                await target_page.locator(f"text={button_text}").first.click(timeout=2000)
                self.log(f"Clicked checkout button: {button_text}")
                return
            except Exception:  # pylint: disable=broad-exception-caught
                continue

        self.log("Checkout button not found. Please complete checkout manually.")

    async def _locate_cart_page(self, browser: Browser, current_page: Page) -> Optional[Page]:
        try:
            await current_page.goto(CART_URL, wait_until="domcontentloaded", timeout=10000)
            return current_page
        except PlaywrightTimeoutError:
            self.log("Direct cart navigation timed out. Searching existing tabs.")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.log(f"Cart navigation failed: {exc}")

        for context in browser.contexts:
            for page in context.pages:
                try:
                    url = page.url
                except Exception:
                    continue
                if "/cart" in url:
                    return page
        return None

    async def _set_network_conditions(
        self, page: Page, offline: bool = False, latency: int = 0, download_speed: int = 0, upload_speed: int = 0
    ) -> None:
        """Set the network conditions for the page."""
        try:
            await page.context.set_network_conditions(
                offline=offline,
                latency=latency,
                download_speed=download_speed,
                upload_speed=upload_speed,
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.log(f"Error setting network conditions: {exc}")


def build_target_datetime(year: int, month: int, day: int, hour: int, minute: int) -> dt.datetime:
    try:
        target = dt.datetime(year, month, day, hour, minute, 0)
    except ValueError as exc:
        raise ValueError("選擇的日期或時間無效，請重新設定。") from exc

    if target <= dt.datetime.now():
        raise ValueError("目標時間必須晚於目前時間。")

    return target


class BotApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("LionCrew 搶購助手")
        self.resizable(False, False)

        self._chrome_process: Optional[subprocess.Popen] = None
        self._log_queue: "queue.Queue[str]" = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._target_time: Optional[dt.datetime] = None

        self._build_widgets()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(200, self._process_log_queue)
        self._launch_chrome()

    def _launch_chrome(self) -> None:
        chrome_path = get_chrome_path()
        if not chrome_path:
            messagebox.showerror(
                "錯誤",
                "找不到 Google Chrome 安裝路徑。\n請確認已安裝 Chrome 瀏覽器。",
            )
            self.destroy()
            return

        port = self.port_entry.get()
        # Create a dedicated profile directory in the same folder as the script/exe
        user_data_dir = os.path.join(os.getcwd(), "LionCrewBot_Profile")

        # normalize and ensure profile path exists
        user_data_dir = os.path.abspath(user_data_dir)
        os.makedirs(user_data_dir, exist_ok=True)

        self._append_log(f"使用設定檔路徑: {user_data_dir}")
        self._append_log("正在啟動 Chrome 瀏覽器...")

        # validate port value to prevent injection through malformed input
        try:
            port_int = int(port)
            if not (1 <= port_int <= 65535):
                raise ValueError("Port out of range")
        except Exception as e:
            messagebox.showerror("錯誤", f"無效的 CDP 連接埠：{port} ({e})")
            self.destroy()
            return

        try:
            cmd = [
                chrome_path,
                f"--remote-debugging-port={port_int}",
                f"--user-data-dir={user_data_dir}",
                "--no-first-run",
                "--no-default-browser-check",
                LIONCREW_BASE_URL,
            ]
            # use a list and ensure shell=False (default) to avoid shell injection
            self._chrome_process = subprocess.Popen(cmd, shell=False)
            self._append_log(f"Chrome 已啟動 (PID: {self._chrome_process.pid})。")
            self._append_log("請在新開啟的 Chrome 視窗中登入您的 LionCrew 帳號。")
        except Exception as e:
            messagebox.showerror("錯誤", f"無法啟動 Chrome：\n{e}")
            self.destroy()

    def _build_widgets(self) -> None:
        padding = {"padx": 10, "pady": 5}

        now = dt.datetime.now()
        default_time = (now + dt.timedelta(minutes=1)).replace(second=0, microsecond=0)

        time_frame = tk.LabelFrame(self, text="目標日期時間")
        time_frame.grid(row=0, column=0, columnspan=2, sticky="we", padx=10, pady=(10, 0))

        self.year_var = tk.IntVar(value=default_time.year)
        self.month_var = tk.IntVar(value=default_time.month)
        self.day_var = tk.IntVar(value=default_time.day)
        self.hour_var = tk.IntVar(value=default_time.hour)
        self.minute_var = tk.IntVar(value=default_time.minute)

        tk.Label(time_frame, text="年").grid(row=0, column=0, padx=5, pady=5)
        self.year_spin = tk.Spinbox(
            time_frame,
            from_=now.year - 1,
            to=now.year + 2,
            textvariable=self.year_var,
            width=6,
            wrap=False,
        )
        self.year_spin.grid(row=0, column=1, padx=5, pady=5)

        tk.Label(time_frame, text="月").grid(row=0, column=2, padx=5, pady=5)
        self.month_spin = tk.Spinbox(
            time_frame,
            from_=1,
            to=12,
            textvariable=self.month_var,
            width=4,
            wrap=True,
        )
        self.month_spin.grid(row=0, column=3, padx=5, pady=5)

        tk.Label(time_frame, text="日").grid(row=0, column=4, padx=5, pady=5)
        self.day_spin = tk.Spinbox(
            time_frame,
            from_=1,
            to=31,
            textvariable=self.day_var,
            width=4,
            wrap=True,
        )
        self.day_spin.grid(row=0, column=5, padx=5, pady=5)

        tk.Label(time_frame, text="時 (24小時制)").grid(row=1, column=0, padx=5, pady=5)
        self.hour_spin = tk.Spinbox(
            time_frame,
            from_=0,
            to=23,
            textvariable=self.hour_var,
            width=4,
            wrap=True,
        )
        self.hour_spin.grid(row=1, column=1, padx=5, pady=5)

        tk.Label(time_frame, text="分").grid(row=1, column=2, padx=5, pady=5)
        self.minute_spin = tk.Spinbox(
            time_frame,
            from_=0,
            to=59,
            textvariable=self.minute_var,
            width=4,
            wrap=True,
        )
        self.minute_spin.grid(row=1, column=3, padx=5, pady=5)

        tk.Label(time_frame, text="秒固定為 00", fg="gray").grid(row=1, column=4, columnspan=2, padx=5, pady=5, sticky="w")

        self.year_var.trace_add("write", self._update_day_limit)
        self.month_var.trace_add("write", self._update_day_limit)
        self._update_day_limit()

        tk.Label(self, text="商品關鍵字 (可輸入多個, 以逗號分隔)").grid(row=1, column=0, sticky="w", **padding)
        self.keyword_entry = tk.Entry(self, width=28)
        self.keyword_entry.grid(row=1, column=1, **padding)

        tk.Label(self, text="刷新間隔 (秒)").grid(row=2, column=0, sticky="w", **padding)
        self.interval_entry = tk.Entry(self, width=28)
        self.interval_entry.insert(0, "0.5")
        self.interval_entry.grid(row=2, column=1, **padding)

        tk.Label(self, text="CDP 連接埠 (Chrome remote debugging)").grid(row=3, column=0, sticky="w", **padding)
        self.port_entry = tk.Entry(self, width=28)
        self.port_entry.insert(0, "9222")
        self.port_entry.grid(row=3, column=1, **padding)

        self.countdown_var = tk.StringVar(value="尚未啟動")
        tk.Label(self, textvariable=self.countdown_var, fg="blue").grid(row=4, column=0, columnspan=2, **padding)

        button_frame = tk.Frame(self)
        button_frame.grid(row=5, column=0, columnspan=2, **padding)
        self.start_button = tk.Button(button_frame, text="開始", command=self._start_bot)
        self.start_button.grid(row=0, column=0, padx=5)
        self.stop_button = tk.Button(button_frame, text="停止", command=self._stop_bot, state=tk.DISABLED)
        self.stop_button.grid(row=0, column=1, padx=5)

        self.log_text = tk.Text(self, width=60, height=16, state=tk.DISABLED)
        self.log_text.grid(row=6, column=0, columnspan=2, padx=10, pady=(0, 10))

    def _start_bot(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            messagebox.showinfo("提醒", "Bot 已經在執行中。")
            return

        try:
            target_time = build_target_datetime(
                self.year_var.get(),
                self.month_var.get(),
                self.day_var.get(),
                self.hour_var.get(),
                self.minute_var.get(),
            )
            keywords = [kw.strip() for kw in self.keyword_entry.get().split(",") if kw.strip()]
            if not keywords:
                raise ValueError("至少輸入一個商品關鍵字。")
            refresh = float(self.interval_entry.get())
            if refresh <= 0:
                raise ValueError("刷新間隔必須大於 0。")
            port = int(self.port_entry.get())
        except ValueError as exc:
            messagebox.showerror("輸入錯誤", str(exc))
            return

        self._target_time = target_time
        config = BotConfig(
            target_time=target_time,
            keywords=[kw.lower() for kw in keywords],
            refresh_interval=refresh,
            cdp_port=port,
        )
        self._stop_event.clear()

        self._worker_thread = threading.Thread(
            target=self._run_bot_thread,
            args=(config,),
            daemon=True,
        )
        self._worker_thread.start()
        self.start_button.config(state=tk.DISABLED)
        self.stop_button.config(state=tk.NORMAL)
        while not self._log_queue.empty():
            try:
                self._log_queue.get_nowait()
            except queue.Empty:
                break
        self._append_log("Bot 已啟動，等待目標時間。")
        self._update_countdown()

    def _run_bot_thread(self, config: BotConfig) -> None:
        asyncio.run(self._async_worker(config))
        self._stop_event.set()
        self._append_log("Bot 執行結束。")
        self._reset_buttons()

    async def _async_worker(self, config: BotConfig) -> None:
        bot = PurchaseBot(config, self._stop_event, self._log_queue)
        await bot.run()

    def _stop_bot(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            self._stop_event.set()
            self._append_log("停止指令已送出。")
        self._reset_buttons()

    def _reset_buttons(self) -> None:
        self.start_button.config(state=tk.NORMAL)
        self.stop_button.config(state=tk.DISABLED)

    def _update_day_limit(self, *_: object) -> None:
        try:
            year = self.year_var.get()
            month = self.month_var.get()
        except tk.TclError:
            return
        if month < 1 or month > 12:
            return

        max_day = calendar.monthrange(year, month)[1]
        self.day_spin.config(to=max_day)
        if self.day_var.get() > max_day:
            self.day_var.set(max_day)
        if self.day_var.get() < 1:
            self.day_var.set(1)

    def _update_countdown(self) -> None:
        if self._stop_event.is_set() or self._target_time is None:
            self.countdown_var.set("已停止或未啟動")
            return

        remaining = (self._target_time - dt.datetime.now()).total_seconds()
        if remaining <= 0:
            self.countdown_var.set("正在執行...")
            return

        minutes, seconds = divmod(int(remaining), 60)
        self.countdown_var.set(f"倒數 {minutes:02d}:{seconds:02d}")
        self.after(200, self._update_countdown)

    def _append_log(self, message: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _process_log_queue(self) -> None:
        try:
            while True:
                message = self._log_queue.get_nowait()
                self._append_log(message)
        except queue.Empty:
            pass
        finally:
            self.after(200, self._process_log_queue)

    def _on_close(self) -> None:
        if self._worker_thread and self._worker_thread.is_alive():
            if not messagebox.askyesno("確認", "Bot 仍在運作，確定要關閉嗎？"):
                return
            self._stop_event.set()

        if self._chrome_process:
            self._append_log("正在關閉 Chrome 瀏覽器...")
            try:
                self._chrome_process.terminate()
                self._chrome_process.wait(timeout=5)
                self._append_log("Chrome 已關閉。")
            except (subprocess.TimeoutExpired, Exception) as e:
                self._append_log(f"關閉 Chrome 時發生錯誤: {e}，將強制終止。")
                if self._chrome_process:
                    self._chrome_process.kill()

        self.destroy()


def main() -> None:
    app = BotApp()
    app.mainloop()


if __name__ == "__main__":
    main()
